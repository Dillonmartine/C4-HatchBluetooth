"""Load the panel with NO LAN key/port and a fake Navigator window.C4 that routes into the
driver's UIRequest(); verify it renders and that taps reach the Hatch."""
import sys, pathlib, re, subprocess, json, urllib.parse
sys.path.insert(0, str(pathlib.Path(__file__).parent))
exec(open(pathlib.Path(__file__).parent / "preview.py").read().split("mode = sys.argv")[0])

class C4Route(Static):
    def do_GET(self):
        if self.path.startswith("/c4?"):
            q = urllib.parse.parse_qs(self.path.split("?", 1)[1])
            with LOCK:
                reply = G.UIRequest(q["cmd"][0], q.get("params", ["{}"])[0])
            b = str(reply).encode()
            self.send_response(200); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
            return
        return super().do_GET()
srv = TS(("127.0.0.1", 8098), C4Route); threading.Thread(target=srv.serve_forever, daemon=True).start()

FAKE_C4 = """<script>
window.C4 = {
  sendCommand: function (cmd, params, async, toProtocol) {
    var x = new XMLHttpRequest();
    x.open('GET', '/c4?cmd=' + encodeURIComponent(cmd) + '&params=' + encodeURIComponent(params), true);
    x.onload = function () { window.onDataToUi && window.onDataToUi(x.responseText); };
    x.send();
  },
  subscribeToDataToUi: function () { window.__subscribed = true; }
};
</script>"""
TAP = """<script>setTimeout(function(){
  var t=document.querySelector('.tile[data-id="rain"]'); t && t.click();
  var c=document.querySelector('.sw[data-c="3d7bff"]'); c && c.click();
  setTimeout(function(){document.body.setAttribute('data-sel',(document.querySelector('.tile.sel')||{}).getAttribute&&document.querySelector('.tile.sel').getAttribute('data-id'));
    document.body.setAttribute('data-sub', String(!!window.__subscribed));},1500);},1500);</script>"""

setup([("power", "on"), ("sound", "ocean"), ("volume", "45"), ("color", "ff6a00"), ("brightness", "30")])
CHECK_INJECT["html"] = TAP
# put the fake C4 before the page's own script
orig = Static.do_GET
def do_GET(self):
    if self.path.split("?")[0].endswith("index.html"):
        body = open(self.translate_path(self.path), encoding="utf-8").read()
        body = body.replace("<script>", FAKE_C4 + "<script>", 1).replace("</body>", TAP + "</body>").encode()
        self.send_response(200); self.send_header("Content-Type", "text/html"); self.send_header("Content-Length", str(len(body)))
        self.end_headers(); self.wfile.write(body); return
    return orig(self)
C4Route.do_GET_static = do_GET
_c4get = C4Route.do_GET
def routed(self):
    if self.path.startswith("/c4?"): return _c4get(self)
    return do_GET(self)
C4Route.do_GET = routed

HTTP_LOG.clear(); SENT.clear()
url = "http://127.0.0.1:8098/driver/hatch_rest_panel/ui/index.html"          # no ?p= / ?k=
r = subprocess.run([CHROME, "--headless=new", "--no-sandbox", "--disable-gpu", "--window-size=1280,800",
                    "--virtual-time-budget=6000", "--dump-dom", url], capture_output=True, text=True, timeout=90)
subprocess.run([CHROME, "--headless=new", "--no-sandbox", "--disable-gpu", "--hide-scrollbars", "--window-size=1280,800",
                "--virtual-time-budget=6000", f"--screenshot={OUT / 'panel_c4bridge.png'}", url], capture_output=True, timeout=90)
dom = r.stdout
tiles = len(re.findall(r'<button class="tile[^"]*" data-id="[a-z]+"', dom))
sel = re.search(r'data-sel="([^"]*)"', dom); sub = re.search(r'data-sub="([^"]*)"', dom)
online = 'statusText">Online' in dom
n = hatch()
print("tiles:", tiles, "| online:", online, "| subscribed:", sub and sub.group(1), "| selected after tap:", sel and sel.group(1))
print("hatch now:", n["sound"], (n["red"], n["green"], n["blue"]))
print("LAN API used:", bool(SENT), "(should be False)")
ok = tiles == 12 and online and sub and sub.group(1) == "true" and sel and sel.group(1) == "rain" \
     and n["sound"] == "rain" and (n["red"], n["green"], n["blue"]) == (61, 123, 255) and not SENT
print("BRIDGE OK" if ok else "BRIDGE FAIL")
