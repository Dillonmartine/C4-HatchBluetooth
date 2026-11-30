"""Serve the panel page + driver API (Lua) locally and screenshot it with headless Chrome."""
import json, sys, pathlib, threading, subprocess, time, http.server, socketserver
sys.path.insert(0, str(pathlib.Path(__file__).parent))
from harness import *

OUT = pathlib.Path(os.environ.get("HATCH_PREVIEW_OUT", pathlib.Path(__file__).parent / "out")); OUT.mkdir(exist_ok=True)
CHROME = os.environ.get("CHROME", "google-chrome")

G.OnDriverInit(); G.OnDriverLateInit(); run_timers(max_ms=3000)
key = from_lua(G.PersistData)["panelKey"]
API_PORT = 18234
LOCK = threading.Lock()

def setup(state):
    with LOCK:
        for a, v in state: get("/api/cmd", k=key, a=a, v=v)

CHECK_INJECT = {"html": ""}
class Static(http.server.SimpleHTTPRequestHandler):
    def do_GET(self):
        if self.path.split("?")[0].endswith("index.html") and CHECK_INJECT["html"]:
            body = open(self.translate_path(self.path), encoding="utf-8").read().replace("</body>", CHECK_INJECT["html"] + "</body>").encode()
            self.send_response(200); self.send_header("Content-Type", "text/html"); self.send_header("Content-Length", str(len(body)))
            self.end_headers(); self.wfile.write(body); return
        return super().do_GET()
    def translate_path(self, path):
        p = path.split("?")[0].replace("/driver/hatch_rest_panel/", "/")
        return str(HERE / "www") + p
    def log_message(self, *a): pass

class Api(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        raw = f"GET {self.path} HTTP/1.1\r\nHost: x\r\n\r\n"
        with LOCK:
            st, hd, body = panel(raw)
        self.send_response(st)
        for k, v in hd.items():
            if k.lower() not in ("connection", "content-length"): self.send_header(k, v)
        b = body.encode(); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def log_message(self, *a): pass

class TS(socketserver.ThreadingMixIn, http.server.HTTPServer): daemon_threads = True
for port, h in ((8099, Static), (API_PORT, Api)):
    s = TS(("127.0.0.1", port), h); threading.Thread(target=s.serve_forever, daemon=True).start()

def shot(name, w, h, state=None):
    if state: setup(state)
    url = f"http://127.0.0.1:8099/driver/hatch_rest_panel/ui/index.html?p={API_PORT}&k={key}"
    out = str(OUT / f"{name}.png")
    subprocess.run([CHROME, "--headless=new", "--no-sandbox", "--disable-gpu", "--hide-scrollbars",
                    f"--window-size={w},{h}", "--virtual-time-budget=3000", f"--screenshot={out}", url],
                   capture_output=True, timeout=60)
    print("wrote", out)

mode = sys.argv[1] if len(sys.argv) > 1 else "all"
shot("panel_on", 800, 1180, [("power", "on"), ("sound", "ocean"), ("volume", "45"),
                             ("color", "ff6a00"), ("brightness", "30")])
shot("panel_phone", 390, 1500)
OFFLINE.add("AA:BB:CC:DD:EE:01"); api.hatches["nursery"]._client = None
shot("panel_offline", 800, 520, [("power", "off")])
