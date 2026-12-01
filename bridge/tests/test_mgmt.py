"""Kernel mgmt 'Get Connection Information' encoding/decoding, and a full round
trip through a fake control socket (no Bluetooth hardware needed)."""
import os, sys, socket, struct, threading, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import hatch_rest.mgmt as m

ADDR = "AA:BB:CC:DD:EE:01"
LE = bytes([0x01, 0xEE, 0xDD, 0xCC, 0xBB, 0xAA])          # little-endian

# request bytes: opcode 0x0031, index 0, len 7, bdaddr LE, type 2
req = m.build_get_conn_info(0, ADDR, m.ADDR_LE_RANDOM)
assert req == struct.pack("<HHH", 0x31, 0, 7) + LE + b"\x02", req.hex()
assert m.build_get_conn_info(1, ADDR, 1)[2:4] == b"\x01\x00"            # adapter index

def complete(status, rssi=-67, addr=LE, opcode=0x31, idx=0):
    body = struct.pack("<HB", opcode, status) + addr + b"\x02" + struct.pack("<bbb", rssi, 8, 10)
    return struct.pack("<HHH", 0x0001, idx, len(body)) + body

assert m.parse_reply(complete(0, -67), 0, ADDR) == ("rssi", -67)
assert m.parse_reply(complete(0, -91), 0, ADDR) == ("rssi", -91)
assert m.parse_reply(complete(0x02), 0, ADDR) == ("status", 0x02)       # not connected
assert m.parse_reply(complete(0, 127), 0, ADDR) == ("status", 0x0C)     # rssi unavailable
assert m.parse_reply(complete(0, addr=bytes(6)), 0, ADDR) is None       # other device's reply
assert m.parse_reply(complete(0, opcode=0x30), 0, ADDR) is None         # other command
assert m.parse_reply(complete(0, idx=1), 0, ADDR) is None               # other adapter
status_ev = struct.pack("<HHH", 0x0002, 0, 3) + struct.pack("<HB", 0x31, 0x14)
assert m.parse_reply(status_ev, 0, ADDR) == ("status", 0x14)            # permission denied
assert m.parse_reply(struct.pack("<HHH", 0x000B, 0, 0), 0, ADDR) is None  # unrelated event

# full round trip through a fake kernel: an unrelated event first, then our reply
def run(reply_packets, delay_reply=False):
    a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    a.setblocking(False)
    m._open_control_socket = lambda: os.dup(a.fileno())
    got = {}
    def kernel():
        got["req"] = b.recv(64)
        if not delay_reply:
            for p in reply_packets: b.send(p)
    t = threading.Thread(target=kernel); t.start()
    try:
        return m.get_conn_rssi(ADDR, m.ADDR_LE_RANDOM, 0, timeout=0.5), got
    finally:
        t.join(); a.close(); b.close()

rssi, got = run([struct.pack("<HHH", 0x000B, 0, 0), complete(0, -72)])
assert rssi == -72 and got["req"] == req, (rssi, got)
try:
    run([complete(0x02)]); raise SystemExit("expected MgmtError")
except m.MgmtError as e:
    assert str(e) == "not connected"
try:
    run([], delay_reply=True); raise SystemExit("expected TimeoutError")
except TimeoutError:
    pass
print("MGMT OK")
