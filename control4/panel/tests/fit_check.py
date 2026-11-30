"""Render the panel at common screen sizes; fail if anything scrolls/overflows."""
import sys, pathlib, re, subprocess
sys.path.insert(0, str(pathlib.Path(__file__).parent))
src = open(pathlib.Path(__file__).parent / "preview.py").read().split("mode = sys.argv")[0]
exec(src)
setup([("power", "on"), ("sound", "ocean"), ("volume", "45"), ("color", "ff6a00"), ("brightness", "30")])
CHECK_INJECT["html"] = CHECK if False else ""
url = f"http://127.0.0.1:8099/driver/hatch_rest_panel/ui/index.html?p={API_PORT}&k={key}"
CHECK = """<script>setTimeout(function(){var bad=[];var all=document.querySelectorAll('.card,.tile,.sw,.scene,.step,.power,header');
for(var i=0;i<all.length;i++){var e=all[i],r=e.getBoundingClientRect();if(e.offsetParent===null)continue;
if(r.bottom>window.innerHeight+1||r.right>window.innerWidth+1||e.scrollHeight>e.clientHeight+2&&e.className.indexOf('card')<0)bad.push(e.className+':'+Math.round(r.bottom));}
document.body.setAttribute('data-bad',bad.slice(0,6).join('|'));},2000);</script>"""
CHECK_INJECT["html"] = CHECK
sizes = [("T4 in-app", 1280, 680), ("T3 in-app", 1024, 520), ("phone in-app", 393, 700), ("small in-app", 360, 560),
         ("T4 8in / T5", 1280, 800), ("T3 7in", 1024, 600), ("iPad land", 1180, 820), ("iPad port", 820, 1180),
         ("iPhone 15", 393, 852), ("small Android", 360, 640), ("10in 1080p", 1920, 1080)]
from PIL import Image
ok = True
for name, w, h in sizes:
    out = str(OUT / f"fit_{w}x{h}.png")
    for flag, arg in (("dump", "--dump-dom"), ("shot", f"--screenshot={out}")):
        r = subprocess.run([CHROME, "--headless=new", "--no-sandbox", "--disable-gpu", "--hide-scrollbars",
                            f"--window-size={w},{h}", "--virtual-time-budget=4000", arg, url],
                           capture_output=True, text=True, timeout=90)
        if flag == "dump":
            fit = re.search(r'data-fit="([^"]*)"', r.stdout); bad = re.search(r'data-bad="([^"]*)"', r.stdout)
            sh, ih = (fit.group(1).split("/") if fit else ("?", "?"))
            good = fit and int(sh) <= int(ih) and bad and bad.group(1) == ""
            ok &= bool(good)
            g_ = re.search(r'<div class="(grid[^"]*)" id="sounds"( style="[^"]*")?', r.stdout)
            ico = (g_.group(1) + (" " + re.sub(r'.*--ico: ?([0-9]+px).*', r'icons \1', g_.group(2)) if g_ and g_.group(2) else "")) if g_ else "?"
            print(f"{'OK  ' if good else 'FAIL'} {name:14} {w}x{h}  scroll {sh}/{ih}  {ico}  {bad.group(1) if bad else 'no-check'}")
print("ALL FIT" if ok else "SOME FAIL")
