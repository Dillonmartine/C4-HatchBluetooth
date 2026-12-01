"""Runs the API against two simulated Hatch Rest units (no Bluetooth needed)."""
import os, sys, pathlib, tempfile, asyncio
ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

cfg = pathlib.Path(tempfile.mkdtemp()) / "config.yaml"
cfg.write_text((ROOT / "config.example.yaml").read_text())
os.environ.update(HATCH_COOLDOWN="0", HATCH_TOKEN="secret", HATCH_CONFIG_FILE=str(cfg), HATCH_IDLE_DISCONNECT="0.1")

import hatch_rest.device as dev

def blank():
    return bytearray(b"\x00" * 5 + b"C" + bytes([255, 0, 0, 100]) + b"S" + bytes([3, 50]) + b"P" + bytes([0xC0]) + b"\x00")

STATE = {"AA:BB:CC:DD:EE:01": blank(), "AA:BB:CC:DD:EE:02": blank()}
WRITES = {a: [] for a in STATE}
OFFLINE = set()
CONNECTING = {"now": 0, "max": 0}

class FakeClient:
    def __init__(self, d, **kw): self.addr = d.address; self.is_connected = False
    async def connect(self):
        CONNECTING["now"] += 1; CONNECTING["max"] = max(CONNECTING["max"], CONNECTING["now"])
        await asyncio.sleep(0.02)
        CONNECTING["now"] -= 1
        if self.addr in OFFLINE: raise dev.BleakError("not found")
        self.is_connected = True
    async def disconnect(self): self.is_connected = False
    async def write_gatt_char(self, ch, data, response=True):
        cmd = data.decode(); WRITES[self.addr].append(cmd); s = STATE[self.addr]
        op, v = cmd[:2], bytes.fromhex(cmd[2:])
        if op == "SI": s[14] = 0x00 if v[0] else 0xC0
        elif op == "SN": s[11] = v[0]
        elif op == "SV": s[12] = v[0]
        elif op == "SC": s[6:10] = v
    async def read_gatt_char(self, ch): return bytes(STATE[self.addr])

class FakeScanner:
    @staticmethod
    async def find_device_by_address(a, timeout=10): return type("D", (), {"address": a, "name": "Hatch Rest"})()

dev.BleakClient = FakeClient
dev.BleakScanner = FakeScanner
dev.asyncio.sleep.__module__  # keep real sleep

from fastapi.testclient import TestClient
from hatch_rest.api import app
import hatch_rest.api as api
for h in api.hatches.values(): h.retries = 1

T = {"token": "secret"}
N, B = "AA:BB:CC:DD:EE:01", "AA:BB:CC:DD:EE:02"
with TestClient(app) as c:
    # everything is behind the token, including /health, /signal and the docs
    for path in ("/health", "/signal", "/devices", "/nursery/status"):
        assert c.get(path).status_code == 401, path
    assert c.get("/health", params={"token": "nope"}).status_code == 401
    for path in ("/docs", "/openapi.json", "/redoc"):
        assert c.get(path).status_code == 404, path
    h = c.get("/health", params=T).json(); assert set(h["devices"]) == {"nursery", "big-girl-room"}
    assert c.get("/nursery/status").status_code == 401
    assert c.get("/devices", params=T).json()["nursery"]["address"] == N

    # single device -> flat state, only that unit touched
    r = c.get("/nursery/power/on", params=T).json(); assert r["power"] is True
    assert WRITES[N] == ["SI01"] and WRITES[B] == []

    # all -> keyed results, both touched, connects serialized
    r = c.get("/all/sound/rain", params=T).json()
    assert r["nursery"]["sound"] == "rain" and r["big-girl-room"]["sound"] == "rain"
    assert CONNECTING["max"] == 1, CONNECTING

    # comma list
    r = c.get("/nursery,big-girl-room/volume/40", params=T).json()
    assert r["nursery"]["volume"] == 102 and r["big-girl-room"]["volume"] == 102

    # unknown device / reserved
    assert c.get("/garage/power/on", params=T).status_code == 404

    # scene with per-device override
    r = c.get("/all/scene/bedtime", params=T).json()
    assert r["nursery"]["volume_pct"] == 35 and r["nursery"]["red"] == 255
    assert r["big-girl-room"]["volume_pct"] == 25 and r["big-girl-room"]["blue"] == 255
    assert r["big-girl-room"]["sound"] == "noise"  # inherited from global
    assert c.get("/all/scene/off", params=T).json()["nursery"]["power"] is False
    assert c.get("/all/scene/nope", params=T).status_code == 404
    eff = c.get("/scenes", params=T).json()["effective"]
    assert eff["big-girl-room"]["bedtime"]["volume"] == 25

    # other single-device actions
    v0 = c.get("/nursery/status", params=T).json()["volume"]
    assert c.get("/nursery/volume/up", params=T).json()["volume"] == v0 + 26
    assert c.get("/nursery/color/00ff00", params={**T, "brightness": 50}).json()["green"] == 255
    assert c.get("/nursery/brightness/20", params=T).json()["green"] == 255
    assert c.post("/big-girl-room/state", params=T, json={"power": True, "sound": "ocean"}).json()["sound"] == "ocean"
    assert c.get("/nursery/power/toggle", params=T).json()["power"] is True

    # identify blinks then restores
    before = c.get("/nursery/status", params=T).json()
    WRITES[N].clear()
    after = c.get("/nursery/identify", params=T).json()
    assert WRITES[N].count("SCffffffff") == 3 and (after["green"], after["brightness"]) == (before["green"], before["brightness"])

    # one unit offline: partial success on /all, 503 on that unit alone
    OFFLINE.add(B); api.hatches["big-girl-room"]._client = None
    r = c.get("/all/power/off", params=T)
    assert r.status_code == 200 and r.json()["nursery"]["power"] is False and "error" in r.json()["big-girl-room"]
    assert c.get("/big-girl-room/power/on", params=T).status_code == 503
    OFFLINE.add(N); api.hatches["nursery"]._client = None
    assert c.get("/all/power/on", params=T).status_code == 503
print("ALL OK")
