"""Stay-connected latency + fail-fast behaviour, with simulated Bluetooth delays."""
import os, sys, pathlib, tempfile, asyncio, time
from concurrent.futures import ThreadPoolExecutor
ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
cfg = pathlib.Path(tempfile.mkdtemp()) / "config.yaml"
cfg.write_text((ROOT / "config.example.yaml").read_text())
os.environ.update(HATCH_TOKEN="secret", HATCH_CONFIG_FILE=str(cfg), HATCH_KEEP_CONNECTED="true",
                  HATCH_OP_DEADLINE="4", HATCH_CONNECT_TIMEOUT="2", HATCH_COOLDOWN="2", HATCH_KEEPALIVE_INTERVAL="0.3")
import hatch_rest.device as dev

SCAN_S, CONNECT_S, WRITE_S = 0.8, 0.8, 0.02          # realistic-ish costs
def blank(): return bytearray(b"\0"*5+b"C"+bytes([255,0,0,100])+b"S"+bytes([3,50])+b"P"+bytes([0xC0])+b"\0")
N, B = "AA:BB:CC:DD:EE:01", "AA:BB:CC:DD:EE:02"
STATE = {N: blank(), B: blank()}
HANG, CONNECTS, CLIENTS = set(), {N: 0, B: 0}, {}
STALE, BTCTL, DISCONNECTED_ATTEMPTS = {N}, [], []      # nursery starts locked by a leftover BlueZ link
async def fake_btctl(*args, timeout=8.0):
    BTCTL.append(args)
    if args[0] == "info":
        return f"Device {args[1]}\n\tConnected: {'yes' if args[1] in STALE else 'no'}\n"
    if args[0] == "disconnect":
        STALE.discard(args[1]); return "Successful disconnected\n"
    return ""
dev.bluetoothctl = fake_btctl
RSSI = {N: -61, B: -84}
BTMGMT_MODE = {"m": "ok"}
async def fake_btmgmt(*args, timeout=5.0):
    addr, t = args[-1], args[args.index("-t") + 1]
    if BTMGMT_MODE["m"] == "denied": return "Unable to get connection info. status 0x14 (Permission Denied)\n"
    if BTMGMT_MODE["m"] == "missing": return ""
    if BTMGMT_MODE["m"] == "hang": return "__TIMEOUT__"
    if t != "2": return "Get Connection Information for %s failed: Not Connected\n" % addr   # wrong type
    return f"Connection Information for {addr} (LE Random)\n\tRSSI {RSSI[addr]}\tTX power 8\tmaximum TX power 10\n"
dev.btmgmt = fake_btmgmt
class FakeClient:
    def __init__(s, d, disconnected_callback=None, timeout=10, **k):
        s.a = d.address; s.is_connected = False; s.cb = disconnected_callback; s.timeout = timeout; CLIENTS[s.a] = s
    async def connect(s):
        if s.a in STALE or s.a in HANG:                                # like real BLE: give up after the connect timeout
            await asyncio.sleep(s.timeout); raise asyncio.TimeoutError("connect timed out")
        await asyncio.sleep(CONNECT_S); s.is_connected = True; CONNECTS[s.a] += 1
    async def disconnect(s):
        if not s.is_connected: DISCONNECTED_ATTEMPTS.append(s.a)    # cleanup of an abandoned attempt
        s.is_connected = False
    def drop(s):                                       # simulate the link dropping
        s.is_connected = False; s.cb and s.cb(s)
    async def write_gatt_char(s, ch, data, response=True):
        await asyncio.sleep(WRITE_S)
        c = data.decode(); st = STATE[s.a]; op, v = c[:2], bytes.fromhex(c[2:])
        if op == "SI": st[14] = 0 if v[0] else 0xC0
        elif op == "SV": st[12] = v[0]
    async def read_gatt_char(s, ch): await asyncio.sleep(WRITE_S); return bytes(STATE[s.a])
class FakeScanner:
    @staticmethod
    async def find_device_by_address(a, timeout=10, **k):
        await asyncio.sleep(SCAN_S); return type("D", (), {"address": a, "name": "Hatch"})()
dev.BleakClient, dev.BleakScanner = FakeClient, FakeScanner

from fastapi.testclient import TestClient
from hatch_rest.api import app
H = {"Authorization": "Bearer secret"}

def timed(c, method, path):
    t = time.perf_counter(); r = c.request(method, path, headers=H); return r, time.perf_counter() - t

with TestClient(app) as c:
    time.sleep(4.5)                                    # keep-alive connects both units in the background
    h = c.get("/health", headers=H).json()["devices"]
    assert h["nursery"]["connected"] and h["big-girl-room"]["connected"], h
    assert ("disconnect", N) in BTCTL and N not in STALE          # leftover link released at start-up
    print("stale BlueZ link at start-up:   released, unit connected")

    r, t = timed(c, "POST", "/nursery/power/on"); assert r.status_code == 200 and r.json()["power"]
    print(f"power on (already connected):   {t*1000:5.0f} ms")
    assert t < 0.5, t
    for v in (20, 40, 60):
        r, t = timed(c, "POST", f"/nursery/volume/{v}"); assert r.status_code == 200
    print(f"volume change:                  {t*1000:5.0f} ms")
    assert t < 0.5 and CONNECTS[N] == 1, (t, CONNECTS)   # no reconnects between commands

    # link drops -> keep-alive reconnects on its own
    CLIENTS[N].drop(); time.sleep(3)
    assert c.get("/health", headers=H).json()["devices"]["nursery"]["connected"] and CONNECTS[N] == 2
    r, t = timed(c, "POST", "/nursery/power/off"); assert r.status_code == 200 and t < 0.5
    print(f"after auto-reconnect:           {t*1000:5.0f} ms")

    # one unit goes unreachable: its request fails within the deadline, not minutes
    CLIENTS[B].drop(); HANG.add(B)
    with ThreadPoolExecutor(2) as ex:
        fb = ex.submit(timed, c, "POST", "/big-girl-room/power/on")
        time.sleep(0.1)
        fn = ex.submit(timed, c, "POST", "/nursery/power/on")     # healthy neighbour meanwhile
        (rb, tb), (rn, tn) = fb.result(), fn.result()
    print(f"unreachable unit fails after:   {tb*1000:5.0f} ms  -> {rb.status_code} {rb.json()['detail'][:60]}")
    print(f"healthy neighbour meanwhile:    {tn*1000:5.0f} ms")
    assert rb.status_code == 503 and tb < 5, (rb.status_code, tb)
    assert rn.status_code == 200 and tn < 0.5, (rn.status_code, tn)

    assert B in DISCONNECTED_ATTEMPTS, DISCONNECTED_ATTEMPTS        # abandoned attempt torn down
    print("abandoned connect attempt:      cleaned up (no leaked link)")

    # during cooldown: immediate error instead of another wait
    r, t = timed(c, "POST", "/big-girl-room/power/on")
    print(f"retry during cooldown:          {t*1000:5.0f} ms  -> {r.status_code} {r.json()['detail'][-25:]}")
    assert r.status_code == 503 and t < 0.2 and "retrying in" in r.json()["detail"]

    # unit comes back: keep-alive reconnects after the cooldown, commands instant again
    HANG.discard(B); time.sleep(6)
    r, t = timed(c, "POST", "/big-girl-room/power/on")
    print(f"recovered unit:                 {t*1000:5.0f} ms  -> {r.status_code}")
    assert r.status_code == 200 and t < 0.5
    CLIENTS[N].drop(); STALE.add(N); BTCTL.clear()
    time.sleep(8)
    assert c.get("/health", headers=H).json()["devices"]["nursery"]["connected"], c.get("/health", headers=H).json()
    assert ("disconnect", N) in BTCTL
    print("stale link mid-run:             released after a failed attempt, reconnected")
    # live signal strength while connected (no scan)
    sig = c.get("/signal", headers=H).json()
    print("signal while running:          ", {k: (v["rssi"], v["quality"]) for k, v in sig.items()})
    assert sig["nursery"]["rssi"] == -61 and sig["nursery"]["quality"] == "good"
    assert sig["big-girl-room"]["rssi"] == -84 and sig["big-girl-room"]["quality"] == "fair"
    RSSI[N] = -70; assert c.get("/signal", headers=H).json()["nursery"]["rssi"] == -70      # fresh each call
    assert c.get("/health", headers=H).json()["devices"]["nursery"]["rssi"] is not None
    BTMGMT_MODE["m"] = "denied"; s2 = c.get("/signal", headers=H).json()["nursery"]
    assert s2["rssi"] == -70 and "CAP_NET_ADMIN" in s2["note"], s2            # last good value kept + reason
    BTMGMT_MODE["m"] = "missing"; assert c.get("/signal", headers=H).json()["nursery"]["note"] == "btmgmt unavailable"
    BTMGMT_MODE["m"] = "hang"
    t0 = time.perf_counter(); s3 = c.get("/signal", headers=H).json()["nursery"]; dt = time.perf_counter() - t0
    print(f"signal with btmgmt hanging:     {dt*1000:5.0f} ms  -> rssi {s3['rssi']} ({s3['note']})")
    assert dt < 1 and s3["rssi"] == -70 and s3["note"] == "btmgmt timed out"
    BTMGMT_MODE["m"] = "ok"; assert c.get("/signal", headers=H).json()["nursery"]["note"] is None
print("LATENCY OK")
