"""Runs driver.lua in Lua 5.1 with a mocked Control4 API, wired to the REAL
bridge app (FastAPI TestClient) with two simulated Hatch units."""
import json, os, sys, pathlib, tempfile, asyncio
HERE = pathlib.Path(__file__).resolve().parents[1]
def _find_bridge(start):
    for p in [start, *start.parents]:
        for cand in (p / "bridge", p / "hatch-rest-pi", p):
            if (cand / "hatch_rest").is_dir():
                return cand
    raise SystemExit("can't find the bridge (folder containing hatch_rest/)")
BRIDGE = _find_bridge(HERE)
sys.path.insert(0, str(BRIDGE))

cfg = pathlib.Path(tempfile.mkdtemp()) / "config.yaml"
cfg.write_text((BRIDGE / "config.example.yaml").read_text())
os.environ.update(HATCH_COOLDOWN="0", HATCH_TOKEN="secret", HATCH_CONFIG_FILE=str(cfg), HATCH_IDLE_DISCONNECT="0")

# --- simulated BLE devices (same as bridge tests) ---
import hatch_rest.device as dev
def blank(): return bytearray(b"\0"*5+b"C"+bytes([255,0,0,100])+b"S"+bytes([3,50])+b"P"+bytes([0xC0])+b"\0")
STATE = {"AA:BB:CC:DD:EE:01": blank(), "AA:BB:CC:DD:EE:02": blank()}
OFFLINE = set()
class FakeClient:
    def __init__(s, d, **k): s.a = d.address; s.is_connected = False
    async def connect(s):
        if s.a in OFFLINE: raise dev.BleakError("not found")
        s.is_connected = True
    async def disconnect(s): s.is_connected = False
    async def write_gatt_char(s, ch, data, response=True):
        c = data.decode(); st = STATE[s.a]; op, v = c[:2], bytes.fromhex(c[2:])
        if op == "SI": st[14] = 0 if v[0] else 0xC0
        elif op == "SN": st[11] = v[0]
        elif op == "SV": st[12] = v[0]
        elif op == "SC": st[6:10] = v
    async def read_gatt_char(s, ch): return bytes(STATE[s.a])
class FakeScanner:
    @staticmethod
    async def find_device_by_address(a, timeout=10): return type("D", (), {"address": a, "name": "Hatch"})()
dev.BleakClient, dev.BleakScanner = FakeClient, FakeScanner

from fastapi.testclient import TestClient
from hatch_rest.api import app
import hatch_rest.api as api
for h in api.hatches.values(): h.retries = 1
client = TestClient(app); client.__enter__()

# --- mocked Control4 runtime ---
from lupa.lua51 import LuaRuntime
lua = LuaRuntime(unpack_returned_tuples=True)
G = lua.globals()

PROXY_OUT, PROPS_OUT, VARS, HTTP_LOG, TIMERS = [], {}, {}, [], []
BRIDGE_DOWN = {"v": False}

def tbl_to_py(t):
    return {k: t[k] for k in t} if t is not None else {}

class Timer:
    def __init__(s, ms, fn, rep): s.ms, s.fn, s.rep, s.dead = ms, fn, rep, False
    def Cancel(s, *_): s.dead = True

def run_timers(max_ms=None, rounds=1):
    """Fire pending timers (optionally only those <= max_ms)."""
    for _ in range(rounds):
        for t in list(TIMERS):
            if t.dead or (max_ms is not None and t.ms > max_ms): continue
            if not t.rep: TIMERS.remove(t); t.dead = True
            t.fn(t)

def do_http(method, url, body, headers, cb):
    h = tbl_to_py(headers)
    HTTP_LOG.append((method, url.split(":8080")[1], body))
    if BRIDGE_DOWN["v"]:
        cb(1, "", 0, None, "Connection refused"); return
    path = url.split(":8080")[1]
    r = client.request(method, path, headers=h, content=body or None)
    cb(1, r.text, r.status_code, None, None)

C4 = {
    "SendToProxy": lambda self, b, cmd, params, *rest: PROXY_OUT.append((cmd, tbl_to_py(params))),
    "UpdateProperty": lambda self, k, v: PROPS_OUT.__setitem__(k, v),
    "SetVariable": lambda self, k, v: VARS.__setitem__(k, v),
    "AddVariable": lambda self, *a: VARS.__setitem__(a[0], a[1]),
    "urlGet": lambda self, url, headers, verify, cb: do_http("GET", url, None, headers, cb),
    "urlPost": lambda self, url, body, headers, verify, cb: do_http("POST", url, body, headers, cb),
    "SetTimer": lambda self, ms, fn, rep=False: (TIMERS.append(Timer(ms, fn, rep)) or TIMERS[-1]),
    "JsonDecode": lambda self, s: lua.table_from(json.loads(s), recursive=True),
}
def json_encode(self, t):
    return json.dumps({k: t[k] for k in t})
C4["JsonEncode"] = json_encode
G.C4 = lua.table_from(C4)
props = {"Bridge IP Address": "10.0.0.5", "Bridge Port": "8080", "API Token": "secret",
         "Hatch Device Name": "nursery", "On Scene": "", "On Volume": "0", "Volume Step": "10",
         "Poll Interval (sec)": "30", "Poll Mode": "Cached (no Bluetooth)", "Debug Mode": "Off"}
G.Properties = lua.table_from(props)
lua.execute((HERE / "driver.lua").read_text())

def prop(k, v):
    G.Properties[k] = v; G.OnPropertyChanged(k)
def proxy(cmd, **p): G.ReceivedFromProxy(5001, cmd, lua.table_from(p))
def cmd(c, **p): G.ExecuteCommand(c, lua.table_from(p))
def last_level():
    lv = [p["LIGHT_BRIGHTNESS_CURRENT"] for c, p in PROXY_OUT if c == "LIGHT_BRIGHTNESS_CHANGED"]
    return lv[-1] if lv else None
def nursery(): return client.get("/nursery/status", headers={"Authorization": "Bearer secret"}).json()

# ---------------- tests ----------------
import xml.etree.ElementTree as ET
H = {"Authorization": "Bearer secret"}
def last(cmd_name):
    v = [p for c, p in PROXY_OUT if c == cmd_name]
    return v[-1] if v else None
def nursery(): return client.get("/nursery/status", headers=H).json()
def extras_state():
    x = ET.fromstring(last("EXTRAS_STATE_CHANGED")["XML"])
    return {o.get("id"): o.get("value") for o in x.iter("object")}
def settle(): run_timers(max_ms=250)

G.OnDriverInit(); G.OnDriverLateInit()

# --- startup: online, level, color, extras setup + state
setup = ET.fromstring(last("EXTRAS_SETUP_CHANGED")["XML"])
assert setup.tag == "extras_setup"
objs = {o.get("id"): o for o in setup.iter("object")}
assert objs["volume"].get("type") == "slider" and objs["volume"].get("command") == "HATCH_SET_VOLUME"
assert objs["sound"].get("type") == "list" and len(list(objs["sound"].iter("item"))) == 12
assert ("ONLINE_CHANGED", {"STATE": True}) in PROXY_OUT
assert last("LIGHT_BRIGHTNESS_CHANGED")["LIGHT_BRIGHTNESS_CURRENT"] == 0           # starts off
assert last("LIGHT_COLOR_CHANGED") is not None
assert extras_state() == {"sound": "noise", "volume": "20"}                       # sim: noise, vol 50 raw

# --- on/off via brightness targets (how Light V2 sends them)
proxy("SET_BRIGHTNESS_TARGET", LIGHT_BRIGHTNESS_TARGET=100, RATE=0)               # "On" preset
n = nursery(); assert n["power"] and n["brightness_pct"] == 100
assert last("LIGHT_BRIGHTNESS_CHANGED")["LIGHT_BRIGHTNESS_CURRENT"] == 100
proxy("SET_BRIGHTNESS_TARGET", LIGHT_BRIGHTNESS_TARGET=0, RATE=0)                 # "Off"
assert nursery()["power"] is False and last("LIGHT_BRIGHTNESS_CHANGED")["LIGHT_BRIGHTNESS_CURRENT"] == 0
proxy("TOGGLE"); assert nursery()["power"] is True
proxy("TOGGLE"); assert nursery()["power"] is False

# --- brightness drag (debounced), from on
proxy("SET_BRIGHTNESS_TARGET", LIGHT_BRIGHTNESS_TARGET=40)        # from off: immediate
assert nursery()["brightness_pct"] == 40
HTTP_LOG.clear()
for v in (35, 30, 22, 18): proxy("SET_BRIGHTNESS_TARGET", LIGHT_BRIGHTNESS_TARGET=v)
assert HTTP_LOG == []; settle()
assert len(HTTP_LOG) == 1 and nursery()["brightness_pct"] == 18

# --- color wheel: xy -> rgb -> bridge, and xy reported back exactly (no wheel jitter)
proxy("SET_COLOR_TARGET", LIGHT_COLOR_TARGET_X=0.640074, LIGHT_COLOR_TARGET_Y=0.329971, LIGHT_COLOR_TARGET_COLOR_MODE=0)
n = nursery(); assert (n["red"], n["green"], n["blue"]) == (255, 0, 0), n
c = last("LIGHT_COLOR_CHANGED"); assert abs(c["LIGHT_COLOR_CURRENT_X"] - 0.640074) < 1e-6
assert last("LIGHT_COLOR_CHANGING") is not None
proxy("SET_COLOR_TARGET", LIGHT_COLOR_TARGET_X=0.3, LIGHT_COLOR_TARGET_Y=0.6)          # green
n = nursery(); assert n["green"] == 255 and n["red"] < 120 and n["blue"] < 80, n
proxy("SET_COLOR_TARGET", LIGHT_COLOR_TARGET_X=0.150017, LIGHT_COLOR_TARGET_Y=0.0600066) # blue
n = nursery(); assert n["blue"] == 255 and n["red"] < 10 and n["green"] < 10, n
assert nursery()["brightness_pct"] == 18                                               # color kept brightness
cmd("SET_COLOR", Color="#ff6a00"); n = nursery(); assert (n["red"], n["green"], n["blue"]) == (255, 106, 0)
xy = last("LIGHT_COLOR_CHANGED"); rx, ry = xy["LIGHT_COLOR_CURRENT_X"], xy["LIGHT_COLOR_CURRENT_Y"]
assert 0.55 < rx < 0.62 and 0.36 < ry < 0.42, (rx, ry)                               # orange region
cmd("SET_COLOR", Color="gradient"); assert nursery()["gradient"] is True

# --- conversion round-trip sanity (fallback math, no C4 helpers)
for rgb in [(255,0,0),(0,255,0),(0,0,255),(255,106,0),(51,85,255),(255,255,255)]:
    x, y = G.RGBtoXY(*rgb); back = G.XYtoRGB(x, y)
    assert all(abs(a-b) <= 2 for a, b in zip(rgb, back)), (rgb, back)

# --- Extras: volume slider + sound list, each acknowledged with EXTRAS_STATE_CHANGED
PROXY_OUT.clear()
proxy("HATCH_SET_VOLUME", id="volume", value="45"); proxy("HATCH_SET_VOLUME", id="volume", value="55")
settle()
assert nursery()["volume_pct"] == 55 and extras_state()["volume"] == "55"
assert nursery()["brightness_pct"] == 18                                               # untouched
PROXY_OUT.clear()
proxy("HATCH_SET_SOUND", id="sound", value="ocean")
assert nursery()["sound"] == "ocean" and extras_state()["sound"] == "ocean"
assert any(c == "EXTRAS_STATE_CHANGED" for c, _ in PROXY_OUT)
proxy("GET_EXTRAS_SETUP"); assert last("EXTRAS_SETUP_CHANGED")
proxy("GET_EXTRAS_STATE"); assert extras_state()["volume"] == "55"
# setup carries current values as defaults for freshly-loaded UIs
s2 = ET.fromstring(last("EXTRAS_SETUP_CHANGED")["XML"]); o2 = {o.get("id"): o for o in s2.iter("object")}
assert o2["volume"].get("value") == "55" and o2["sound"].get("value") == "ocean"
# extras ack still sent when the bridge fails (so the UI doesn't hang 10s)
BRIDGE_DOWN["v"] = True; PROXY_OUT.clear()
proxy("HATCH_SET_SOUND", id="sound", value="rain")
assert any(c == "EXTRAS_STATE_CHANGED" for c, _ in PROXY_OUT); BRIDGE_DOWN["v"] = False
proxy("HATCH_SET_SOUND", id="sound", value="ocean")

# --- shared power: sound-only (light dark) still shows On at 1%
client.post("/nursery/state", headers=H, json={"power": True, "brightness": 0, "sound": "noise"})
cmd("REFRESH")
assert last("LIGHT_BRIGHTNESS_CHANGED")["LIGHT_BRIGHTNESS_CURRENT"] == 1
assert PROPS_OUT["Power"] == "On" and PROPS_OUT["Brightness"] == "0%"
proxy("SET_BRIGHTNESS_TARGET", LIGHT_BRIGHTNESS_TARGET=0)
assert nursery()["power"] is False
# proxy's "previous" On level would now be 1%; driver restores last real brightness (18)
proxy("SET_BRIGHTNESS_TARGET", LIGHT_BRIGHTNESS_TARGET=1)
assert nursery()["brightness_pct"] == 18, nursery()
proxy("SET_BRIGHTNESS_TARGET", LIGHT_BRIGHTNESS_TARGET=0)

# --- On Scene / On Volume
prop("On Scene", "nightlight"); proxy("TOGGLE")
n = nursery(); assert n["power"] and n["brightness_pct"] == 15 and n["sound"] == "none"
proxy("TOGGLE"); prop("On Scene", "")
prop("On Volume", "25"); proxy("TOGGLE"); assert nursery()["volume_pct"] == 25; proxy("TOGGLE")
prop("On Volume", "0")
# explicit level from off ignores On Scene (the user asked for a brightness)
prop("On Scene", "nightlight"); proxy("SET_BRIGHTNESS_TARGET", LIGHT_BRIGHTNESS_TARGET=60)
assert nursery()["brightness_pct"] == 60; prop("On Scene", ""); proxy("TOGGLE")

# --- programming
cmd("TURN_ON"); assert nursery()["power"]
cmd("SET_BRIGHTNESS", Brightness=30); settle(); assert nursery()["brightness_pct"] == 30
cmd("VOLUME_UP"); settle(); assert nursery()["volume_pct"] == 35
cmd("VOLUME_DOWN"); settle(); assert nursery()["volume_pct"] == 25
cmd("SET_VOLUME", Volume=40); settle(); assert nursery()["volume_pct"] == 40
cmd("PLAY_SOUND", Sound="rain"); assert nursery()["sound"] == "rain" and VARS["SOUND"] == "rain"
cmd("RUN_SCENE", Scene="bedtime"); n = nursery(); assert n["volume_pct"] == 35 and n["brightness_pct"] == 10
assert VARS["VOLUME"] == "35" and VARS["BRIGHTNESS"] == "10" and VARS["POWER"] == "1"
cmd("LUA_ACTION", ACTION="IDENTIFY"); assert HTTP_LOG[-1][1] == "/nursery/identify"

# --- keypad: click = on/off; hold top/bottom ramps BRIGHTNESS
proxy("BUTTON_ACTION", BUTTON_ID=1, ACTION=1); proxy("BUTTON_ACTION", BUTTON_ID=1, ACTION=2)
assert nursery()["power"] is False
proxy("BUTTON_ACTION", BUTTON_ID=0, ACTION=1); proxy("BUTTON_ACTION", BUTTON_ID=0, ACTION=2)
assert nursery()["power"] is True
b0, v0 = nursery()["brightness_pct"], nursery()["volume_pct"]
proxy("BUTTON_ACTION", BUTTON_ID=0, ACTION=1); run_timers(max_ms=500); run_timers(max_ms=400)
proxy("BUTTON_ACTION", BUTTON_ID=0, ACTION=0); settle()
assert nursery()["brightness_pct"] == b0 + 20 and nursery()["volume_pct"] == v0
assert ("BUTTON_ACTION", {"BUTTON_ID": 0, "ACTION": 0}) in PROXY_OUT

# --- multi-device target
prop("Hatch Device Name", "all"); proxy("SET_BRIGHTNESS_TARGET", LIGHT_BRIGHTNESS_TARGET=50); settle()
allst = client.get("/all/status", headers=H).json()
assert all(s["power"] and s["brightness_pct"] == 50 for s in allst.values()), allst
proxy("HATCH_SET_VOLUME", id="volume", value="30"); settle()
assert all(s["volume_pct"] == 30 for s in client.get("/all/status", headers=H).json().values())
OFFLINE.add("AA:BB:CC:DD:EE:02"); api.hatches["big-girl-room"]._client = None
proxy("SET_BRIGHTNESS_TARGET", LIGHT_BRIGHTNESS_TARGET=0)
assert PROPS_OUT["Status"].startswith("Partial"); OFFLINE.clear()

# --- failures
prop("Hatch Device Name", "big-girl-room")
OFFLINE.add("AA:BB:CC:DD:EE:02"); api.hatches["big-girl-room"]._client = None
proxy("TOGGLE"); assert last("ONLINE_CHANGED") == {"STATE": False} and PROPS_OUT["Status"].startswith("Hatch unreachable")
cmd("REFRESH"); assert PROPS_OUT["Status"].startswith("Hatch unreachable")       # cached poll doesn't hide it
OFFLINE.clear(); prop("Poll Mode", "Live (uses Bluetooth)"); assert PROPS_OUT["Status"] == "Online"
assert last("ONLINE_CHANGED") == {"STATE": True}
prop("Poll Mode", "Cached (no Bluetooth)")
prop("API Token", "wrong"); assert "401" in PROPS_OUT["Status"]; prop("API Token", "secret")
BRIDGE_DOWN["v"] = True; cmd("REFRESH"); assert PROPS_OUT["Status"].startswith("Bridge unreachable"); BRIDGE_DOWN["v"] = False
prop("Hatch Device Name", "garage"); assert "404" in PROPS_OUT["Status"]; prop("Hatch Device Name", "nursery")

HTTP_LOG.clear(); run_timers(max_ms=30000); assert HTTP_LOG[-1][1] == "/nursery/status?cached=true"
prop("Poll Interval (sec)", "0"); assert not any(not t.dead and t.rep and t.ms >= 1000 for t in TIMERS)
G.OnDriverDestroyed()
print("ALL DRIVER TESTS OK")
