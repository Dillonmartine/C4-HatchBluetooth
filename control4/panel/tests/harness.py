"""Shared harness: driver.lua in Lua 5.1 with a mocked Control4 runtime (incl. server
sockets), wired to the REAL bridge app with two simulated Hatch units."""
import json, os, sys, pathlib, tempfile, re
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

import hatch_rest.device as dev
def blank(): return bytearray(b"\0"*5+b"C"+bytes([255,106,0,40])+b"S"+bytes([3,90])+b"P"+bytes([0xC0])+b"\0")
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
H = {"Authorization": "Bearer secret"}

from lupa.lua51 import LuaRuntime
lua = LuaRuntime(unpack_returned_tuples=True)
G = lua.globals()

PROXY_OUT, PROPS, VARS, HTTP_LOG, TIMERS = [], {}, {}, [], []
SERVERS, SENT, CLOSED, UI_PUSH = {}, {}, [], []
BRIDGE_DOWN = {"v": False}

def py(t): return {k: t[k] for k in t} if t is not None else {}

class Timer:
    def __init__(s, ms, fn, rep): s.ms, s.fn, s.rep, s.dead = ms, fn, rep, False
    def Cancel(s, *_): s.dead = True
def run_timers(max_ms=None):
    for t in list(TIMERS):
        if t.dead or (max_ms is not None and t.ms > max_ms): continue
        if not t.rep: TIMERS.remove(t); t.dead = True
        t.fn(t)

def do_http(method, url, body, headers, cb):
    path = url.split(":8080", 1)[1]
    HTTP_LOG.append((method, path, body))
    if BRIDGE_DOWN["v"]: cb(1, "", 0, None, "Connection refused"); return
    r = client.request(method, path, headers=py(headers), content=body or None)
    cb(1, r.text, r.status_code, None, None)

def to_lua(o):
    if isinstance(o, dict): return lua.table_from({k: to_lua(v) for k, v in o.items()})
    if isinstance(o, list): return lua.table_from([to_lua(v) for v in o])
    return o
def from_lua(t):
    if not hasattr(t, "keys"): return t
    keys = list(t.keys())
    if keys and all(isinstance(k, int) for k in keys) and sorted(keys) == list(range(1, len(keys)+1)):
        return [from_lua(t[k]) for k in sorted(keys)]
    if not keys: return []
    return {k: from_lua(t[k]) for k in keys}

def c4_style(o):
    """Mimic an encoder that writes Lua lists as {"1":..} objects."""
    if isinstance(o, list): return {str(i + 1): c4_style(v) for i, v in enumerate(o)}
    if isinstance(o, dict): return {k: c4_style(v) for k, v in o.items()}
    return o

def create_server(self, port, delim=None, udp=False, ident=None):
    if port in SERVERS: return False, "address in use"
    SERVERS[port] = ident; return True
C4 = {
    "SendToProxy": lambda self, b, cmd, params, *r: PROXY_OUT.append((cmd, py(params))),
    "UpdateProperty": lambda self, k, v: PROPS.__setitem__(k, v),
    "SetVariable": lambda self, k, v: VARS.__setitem__(k, v),
    "AddVariable": lambda self, *a: VARS.__setitem__(a[0], a[1]),
    "urlGet": lambda self, url, h, v, cb: do_http("GET", url, None, h, cb),
    "urlPost": lambda self, url, body, h, v, cb: do_http("POST", url, body, h, cb),
    "SetTimer": lambda self, ms, fn, rep=False: (TIMERS.append(Timer(ms, fn, rep)) or TIMERS[-1]),
    "JsonDecode": lambda self, s: to_lua(json.loads(s)),
    "JsonEncode": lambda self, t: json.dumps(c4_style(from_lua(t)) if os.environ.get("C4_OBJ_ARRAYS") else from_lua(t)),
    "GetDeviceID": lambda self: 1234,
    "GetProxyDevices": lambda self: 1235,
    "GetDeviceDisplayName": lambda self, i: "Nursery Hatch",
    "GetControllerNetworkAddress": lambda self: "127.0.0.1",
    "GetDriverFileName": lambda self: "hatch_rest_panel.c4z",
    "CreateServer": create_server,
    "DestroyServer": lambda self, p: SERVERS.pop(p, None),
    "ServerSend": lambda self, h, data: SENT.__setitem__(h, SENT.get(h, "") + data),
    "ServerCloseClient": lambda self, h: CLOSED.append(h),
    "SendDataToUI": lambda self, xml: UI_PUSH.append(xml),
}
G.C4 = lua.table_from(C4)
props = {"Bridge IP Address": "10.0.0.5", "Bridge Port": "8080", "API Token": "secret",
         "Hatch Device Name": "nursery", "Panel Title": "", "Test Port": "0", "Controller IP Override": "",
         "On Scene": "", "Volume Step": "10", "Poll Interval (sec)": "30",
         "Poll Mode": "Cached (no Bluetooth)", "Debug Mode": "Off"}
G.Properties = lua.table_from(props)
G.PersistData = lua.table_from({})
lua.execute((HERE / "driver.lua").read_text())

_h = [100]
def panel(raw_request):
    """Send a raw HTTP request into the driver's server; return (status, headers, body)."""
    _h[0] += 1; h = _h[0]
    G.OnServerDataIn(h, raw_request, "192.168.1.20", 50000, "hatchpanel")
    resp = SENT.pop(h, "")
    head, _, body = resp.partition("\r\n\r\n")
    lines = head.split("\r\n")
    status = int(lines[0].split()[1]) if lines and lines[0] else 0
    hdrs = dict(l.split(": ", 1) for l in lines[1:] if ": " in l)
    return status, hdrs, body

def get(path, **q):
    from urllib.parse import urlencode
    qs = urlencode(q)
    return panel(f"GET {path}{'?' + qs if qs else ''} HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")

def prop(k, v): G.Properties[k] = v; G.OnPropertyChanged(k)
def cmd(c, **p): G.ExecuteCommand(c, lua.table_from(p))
def hatch(): return client.get("/nursery/status", headers=H).json()
def last(name):
    v = [p for c, p in PROXY_OUT if c == name]
    return v[-1] if v else None

import html as _html
def ui_json(xml):
    m = re.search(r"<hatchpanel>(.*)</hatchpanel>", xml, re.S)
    return json.loads(_html.unescape(m.group(1))) if m else None
def ui(cmd_name, params=None):
    """Simulate Navigator: window.C4.sendCommand(cmd, json, false, true) -> UIRequest."""
    p = json.dumps(params or {})
    return G.UIRequest(cmd_name, lua.table_from(params) if isinstance(params, dict) else p)
