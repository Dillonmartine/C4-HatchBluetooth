import json, sys, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).parent))
from harness import *

G.OnDriverInit(); G.OnDriverLateInit()
assert last("URL_CHANGED") is None                  # not sent before the proxy is ready
run_timers(max_ms=3000)                             # 3 s later
assert last("URL_CHANGED") is not None

# --- server + URL published to the uibutton proxy
port = 18000 + (1234 % 1000)
assert port in SERVERS, SERVERS
url = last("URL_CHANGED")["url"]
key = from_lua(G.PersistData)["panelKey"]
assert url == "controller://driver/hatch_rest_panel/ui/index.html?d=1234", url   # no LAN IP
assert PROPS["Panel Test URL"] == f"http://127.0.0.1/driver/hatch_rest_panel/ui/index.html?p={port}&k={key}&v=4.0.3"
assert len(key) == 24

# --- Navigator JS bridge (UIRequest / SendDataToUI): the remote-capable path
x = ui("HATCH_STATE")
st0 = ui_json(x); assert st0 and st0["dev"] == "1234" and st0["online"] and st0["sound"] == "noise" and "status" not in st0, x
UI_PUSH.clear()
x = ui("HATCH_CMD", {"a": "volume", "v": "52"})                        # params as a table
assert ui_json(x)["volume"] == 52 and hatch()["volume_pct"] == 52
assert UI_PUSH and ui_json(UI_PUSH[-1])["volume"] == 52                 # pushed to open panels
x = G.UIRequest("HATCH_CMD", '{"a":"sound","v":"rain"}')               # params as a JSON string
assert ui_json(x)["sound"] == "rain" and hatch()["sound"] == "rain"
x = G.UIRequest("HATCH_CMD", lua.table_from({"params": '{"a":"sound","v":"ocean"}'}))  # JSON under one key
assert ui_json(x)["sound"] == "ocean"
assert ui_json(ui("HATCH_CMD", {"a": "explode"}))["sound"] == "ocean"   # bad action: state still returned
assert G.UIRequest("SOMETHING_ELSE", lua.table_from({})) == "<hatchpanel/>"
G.HandlePanelRequest_saved = G.HandlePanelRequest
# title with XML-special characters survives the XML wrapping
prop("Panel Title", "Mia & Zoe's <Room>"); assert ui_json(ui("HATCH_STATE"))["title"] == "Mia & Zoe's <Room>"
prop("Panel Title", "")
ui("HATCH_CMD", {"a": "sound", "v": "noise"}); ui("HATCH_CMD", {"a": "volume", "v": "35"})
assert last("ICON_CHANGED") == {"icon": "off"}

# --- auth
assert get("/api/state")[0] == 403
assert get("/api/state", k="nope")[0] == 403
st, hd, body = get("/api/state", k=key)
assert st == 200 and hd["Access-Control-Allow-Origin"] == "*" and hd["Content-Length"] == str(len(body))
s = json.loads(body)
assert s["online"] and s["power"] is False and s["sound"] == "noise" and s["volume"] == 35
assert s["color"] == "ff6a00" and s["brightness"] == 16 and s["title"] == "Nursery Hatch"
assert [x["id"] for x in s["sounds"]][:3] == ["noise", "ocean", "rain"]
assert s["scenes"][:4] == ["bedtime", "nap", "nightlight", "wake"] and s["scenes"][-1] == "off", s["scenes"]
assert CLOSED == [] ; run_timers(max_ms=250); assert len(CLOSED) >= 1    # connection closed after flush

# --- other HTTP edge cases
assert panel("OPTIONS /api/state HTTP/1.1\r\n\r\n")[0] == 204
assert panel("POST /api/state HTTP/1.1\r\n\r\n")[0] == 405
assert panel("garbage\r\n\r\n")[0] == 400
assert get("/nope", k=key)[0] == 404
assert get("/api/cmd", k=key, a="explode")[0] == 400
assert get("/api/cmd", k=key, a="color", v="notacolor")[0] == 400

# --- commands
def c(a, v=None):
    q = {"k": key, "a": a}
    if v is not None: q["v"] = v
    st, _, b = get("/api/cmd", **q); assert st == 200, (a, v, st, b); return json.loads(b)

r = c("power", "on"); assert r["power"] is True and hatch()["power"] is True
assert last("ICON_CHANGED") == {"icon": "on"} and VARS["POWER"] == "1"
c("volume", "60"); assert hatch()["volume_pct"] == 60
c("sound", "ocean"); assert hatch()["sound"] == "ocean" and PROPS["Sound"] == "Ocean"
c("brightness", "45"); assert hatch()["brightness_pct"] == 45
c("color", "3d7bff"); n = hatch(); assert (n["red"], n["green"], n["blue"]) == (61, 123, 255)
c("color", "gradient"); assert hatch()["gradient"] is True
c("brightness", "0"); n = hatch(); assert n["power"] is True and n["brightness_pct"] == 0   # sound keeps going
c("scene", "bedtime"); n = hatch(); assert n["volume_pct"] == 35 and n["brightness_pct"] == 10
r = c("power", "toggle"); assert r["power"] is False and hatch()["power"] is False
assert last("ICON_CHANGED") == {"icon": "off"}
c("brightness", "30"); n = hatch(); assert n["power"] and n["brightness_pct"] == 30          # from off: powers on
c("power", "off")
c("identify"); assert HTTP_LOG[-1][1] == "/nursery/identify"

# url-encoded values
st, _, b = panel(f"GET /api/cmd?k={key}&a=sound&v=white%20noise HTTP/1.1\r\n\r\n")
assert st == 200   # bridge alias handles it
# rev increases with changes
r1 = json.loads(get("/api/state", k=key)[2])["rev"]; c("volume", "20")
r2 = json.loads(get("/api/state", k=key)[2])["rev"]; assert r2 > r1

# --- programming commands still work
cmd("TURN_ON"); assert hatch()["power"]
cmd("SET_VOLUME", Volume=50); assert hatch()["volume_pct"] == 50
cmd("VOLUME_UP"); assert hatch()["volume_pct"] == 60
cmd("SET_BRIGHTNESS", Brightness=25); assert hatch()["brightness_pct"] == 25
cmd("SET_COLOR", Color="#ff2a00"); assert hatch()["red"] == 255
cmd("PLAY_SOUND", Sound="rain"); assert hatch()["sound"] == "rain" and VARS["SOUND"] == "rain"
cmd("RUN_SCENE", Scene="wake"); assert hatch()["green"] == 255
cmd("TURN_OFF"); assert not hatch()["power"]

# --- On Scene when turning on from off
prop("On Scene", "nightlight"); c("power", "on")
n = hatch(); assert n["brightness_pct"] == 15 and n["sound"] == "none"
c("power", "off"); prop("On Scene", "")

# --- safety-net re-send and manual re-send
n_before = len([c for c, _ in PROXY_OUT if c == "URL_CHANGED"])
run_timers(max_ms=20000)
assert len([c for c, _ in PROXY_OUT if c == "URL_CHANGED"]) == n_before + 1
cmd("LUA_ACTION", ACTION="REPUBLISH")
assert len([c for c, _ in PROXY_OUT if c == "URL_CHANGED"]) == n_before + 2
assert last("ICON_CHANGED")["icon"] in ("on", "off")

# --- key rotation invalidates old links
old = key
cmd("LUA_ACTION", ACTION="NEW_KEY")
key = from_lua(G.PersistData)["panelKey"]
assert key != old and get("/api/state", k=old)[0] == 403 and get("/api/state", k=key)[0] == 200
assert f"k={key}" in PROPS["Panel Test URL"]

# --- port: override + conflict reporting
prop("Test Port", "19555"); assert 19555 in SERVERS and port not in SERVERS
assert "p=19555" in PROPS["Panel Test URL"]
SERVERS[19556] = "someone-else"; prop("Test Port", "19556")
assert "unavailable" in PROPS["Status"]
prop("Test Port", "0"); assert port in SERVERS
prop("Controller IP Override", "192.168.1.10"); assert PROPS["Panel Test URL"].startswith("http://192.168.1.10/driver/")
assert last("URL_CHANGED")["url"] == "controller://driver/hatch_rest_panel/ui/index.html?d=1234"
prop("Panel Title", "Girls' Room"); assert json.loads(get("/api/state", k=key)[2])["title"] == "Girls' Room"

# --- offline / errors surface in state
OFFLINE.add("AA:BB:CC:DD:EE:01"); api.hatches["nursery"]._client = None
c("power", "on")
s = json.loads(get("/api/state", k=key)[2])
assert s["online"] is False and "status" not in s and PROPS["Status"].startswith("Hatch unreachable")
assert ui_json(UI_PUSH[-1])["online"] is False                         # offline pushed to open panels
OFFLINE.clear(); prop("Poll Mode", "Live (uses Bluetooth)")
assert json.loads(get("/api/state", k=key)[2])["online"] is True
prop("Poll Mode", "Cached (no Bluetooth)")
BRIDGE_DOWN["v"] = True; cmd("REFRESH")
st_ = json.loads(get("/api/state", k=key)[2])
assert st_["online"] is False and "status" not in st_ and PROPS["Status"].startswith("Bridge unreachable"); BRIDGE_DOWN["v"] = False
prop("API Token", "bad"); assert "401" in PROPS["Status"]; prop("API Token", "secret")

# --- a crash inside a handler still answers (no hung web view)
real = G.HandlePanelRequest
G.HandlePanelRequest = lua.eval("function() error('boom') end")
assert get("/api/state", k=key)[0] == 400
G.HandlePanelRequest = real

G.OnDriverDestroyed(); assert port not in SERVERS and list(SERVERS) == [19556]
print("ALL PANEL TESTS OK")
