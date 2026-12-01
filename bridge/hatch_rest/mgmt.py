"""Read the RSSI of an established Bluetooth LE link straight from the kernel.

Uses the Linux Bluetooth management interface (the same request `btmgmt
conn-info` makes: MGMT_OP_GET_CONN_INFO), over a raw HCI control socket,
so there is no external tool to hang. Needs CAP_NET_ADMIN.
"""
from __future__ import annotations

import ctypes
import ctypes.util
import os
import select
import socket
import struct
import time

AF_BLUETOOTH = 31
BTPROTO_HCI = 1
HCI_DEV_NONE = 0xFFFF
HCI_CHANNEL_CONTROL = 3

MGMT_OP_GET_CONN_INFO = 0x0031
MGMT_EV_CMD_COMPLETE = 0x0001
MGMT_EV_CMD_STATUS = 0x0002

ADDR_LE_PUBLIC = 1
ADDR_LE_RANDOM = 2

STATUS_TEXT = {
    0x02: "not connected", 0x0D: "invalid parameters", 0x11: "adapter not found",
    0x0F: "adapter powered off", 0x14: "permission denied", 0x0C: "not supported",
}


class MgmtError(Exception):
    pass


def bdaddr_bytes(address: str) -> bytes:
    """'AA:BB:CC:DD:EE:FF' -> little-endian 6 bytes, as the kernel expects."""
    parts = address.split(":")
    if len(parts) != 6:
        raise ValueError(f"bad address {address!r}")
    return bytes(int(p, 16) for p in reversed(parts))


def build_get_conn_info(index: int, address: str, addr_type: int) -> bytes:
    params = bdaddr_bytes(address) + bytes([addr_type])
    return struct.pack("<HHH", MGMT_OP_GET_CONN_INFO, index, len(params)) + params


def parse_reply(packet: bytes, index: int, address: str):
    """Return ('rssi', value) / ('status', code) for our reply, or None if the
    packet is some unrelated event on the control channel."""
    if len(packet) < 6:
        return None
    event, idx, plen = struct.unpack_from("<HHH", packet, 0)
    body = packet[6:6 + plen]
    if idx != index or len(body) < 3:
        return None
    if event == MGMT_EV_CMD_COMPLETE:
        opcode, status = struct.unpack_from("<HB", body, 0)
        if opcode != MGMT_OP_GET_CONN_INFO:
            return None
        rp = body[3:]
        if len(rp) >= 7 and rp[:6] != bdaddr_bytes(address):
            return None
        if status != 0:
            return ("status", status)
        if len(rp) < 8:
            raise MgmtError("short reply")
        rssi = struct.unpack_from("<b", rp, 7)[0]
        if rssi == 127:                      # 127 = "not available"
            return ("status", 0x0C)
        return ("rssi", rssi)
    if event == MGMT_EV_CMD_STATUS:
        opcode, status = struct.unpack_from("<HB", body, 0)
        if opcode == MGMT_OP_GET_CONN_INFO:
            return ("status", status)
    return None


class _SockaddrHci(ctypes.Structure):
    _fields_ = [("hci_family", ctypes.c_ushort), ("hci_dev", ctypes.c_ushort), ("hci_channel", ctypes.c_ushort)]


def _open_control_socket() -> int:
    # Python's socket module can't bind HCI_CHANNEL_CONTROL, so use libc directly.
    libc = ctypes.CDLL(ctypes.util.find_library("c") or "libc.so.6", use_errno=True)
    fd = libc.socket(AF_BLUETOOTH, socket.SOCK_RAW | socket.SOCK_CLOEXEC | socket.SOCK_NONBLOCK, BTPROTO_HCI)
    if fd < 0:
        e = ctypes.get_errno()
        raise PermissionError(e, os.strerror(e)) if e in (1, 13) else OSError(e, os.strerror(e))
    addr = _SockaddrHci(AF_BLUETOOTH, HCI_DEV_NONE, HCI_CHANNEL_CONTROL)
    if libc.bind(fd, ctypes.byref(addr), ctypes.sizeof(addr)) < 0:
        e = ctypes.get_errno()
        os.close(fd)
        raise PermissionError(e, os.strerror(e)) if e in (1, 13) else OSError(e, os.strerror(e))
    return fd


def get_conn_rssi(address: str, addr_type: int, index: int = 0, timeout: float = 2.0) -> int:
    """Blocking; call from a thread. Returns RSSI in dBm or raises MgmtError /
    PermissionError / TimeoutError."""
    fd = _open_control_socket()
    try:
        os.write(fd, build_get_conn_info(index, address, addr_type))
        deadline = time.monotonic() + timeout
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError("no reply from kernel")
            r, _, _ = select.select([fd], [], [], left)
            if not r:
                continue
            try:
                pkt = os.read(fd, 1024)
            except BlockingIOError:
                continue
            res = parse_reply(pkt, index, address)
            if res is None:
                continue                     # unrelated event; keep waiting
            kind, val = res
            if kind == "rssi":
                return val
            raise MgmtError(STATUS_TEXT.get(val, f"status 0x{val:02x}"))
    finally:
        os.close(fd)
