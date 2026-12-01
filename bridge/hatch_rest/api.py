"""HTTP API for one or more Hatch Rest (gen 1) units.

Routes are /{target}/<action>, where target is:
  * a device name from config.yaml          e.g. /nursery/power/on
  * a comma-separated list of names         e.g. /nursery,playroom/volume/30
  * "all"                                   e.g. /all/scene/bedtime

Every action endpoint accepts GET *and* POST so simple HTTP drivers
(Control4 generic web/URL drivers, webhooks, curl) can fire them with a plain
URL. Volume and brightness are percent (0-100).

Single-device target -> returns that device's state.
Multi-device target  -> returns {"name": state | {"error": ...}, ...}
                        (HTTP 200 if any succeeded, 503 if all failed).
"""

from __future__ import annotations

import asyncio
import os
import logging
import secrets
from contextlib import asynccontextmanager
from typing import Awaitable, Callable, Optional

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from .config import load_settings
from .device import HatchRest, Sound, State

log = logging.getLogger("hatch_rest.api")
settings = load_settings()
hatches: dict[str, HatchRest] = {
    name: HatchRest(
        address=cfg.address,
        name=name,
        idle_disconnect=settings.idle_disconnect,
        connect_timeout=settings.connect_timeout,
        keep_connected=settings.keep_connected,
        op_deadline=settings.op_deadline,
        cooldown=settings.cooldown,
        keepalive_interval=settings.keepalive_interval,
    )
    for name, cfg in settings.devices.items()
}
if not hatches:
    log.warning("No devices configured. Add them to %s", settings.config_file)

ACTION = ["GET", "POST"]


# ---------------- helpers ----------------

def pct_to_raw(pct: float) -> int:
    return round(max(0, min(100, pct)) * 255 / 100)


def parse_hex(color: str) -> tuple[int, int, int]:
    c = color.lstrip("#")
    if len(c) != 6:
        raise HTTPException(400, "color must be 6 hex digits, e.g. ff8800")
    try:
        return tuple(int(c[i:i + 2], 16) for i in (0, 2, 4))  # type: ignore
    except ValueError:
        raise HTTPException(400, "invalid hex color")


def parse_sound(name: str) -> Sound:
    key = name.lower().replace("-", "").replace("_", "").replace(" ", "")
    aliases = {"white": "noise", "whitenoise": "noise", "lullaby": "brahms",
               "water": "stream", "birds": "bird", "off": "none"}
    key = aliases.get(key, key)
    try:
        return Sound[key]
    except KeyError:
        raise HTTPException(400, f"unknown sound '{name}'. Options: "
                                 + ", ".join(s.name for s in Sound))


def resolve(target: str) -> list[str]:
    t = target.lower()
    if t == "all":
        if not hatches:
            raise HTTPException(404, "no devices configured")
        return list(hatches)
    names = [n.strip() for n in t.split(",") if n.strip()]
    unknown = [n for n in names if n not in hatches]
    if unknown or not names:
        raise HTTPException(404, f"unknown device(s) {unknown or [target]}. "
                                 f"Configured: {list(hatches)} (or 'all')")
    return list(dict.fromkeys(names))  # de-dupe, keep order


Op = Callable[[str, HatchRest], Awaitable[State]]


async def run_on(target: str, op: Op):
    names = resolve(target)
    single = len(names) == 1 and target.lower() != "all"
    if single:
        return (await op(names[0], hatches[names[0]])).to_dict()

    results = await asyncio.gather(*(op(n, hatches[n]) for n in names), return_exceptions=True)
    body, ok = {}, 0
    for n, r in zip(names, results):
        if isinstance(r, HTTPException):
            raise r
        if isinstance(r, Exception):
            log.warning("%s: %s", n, r)
            body[n] = {"error": type(r).__name__, "detail": str(r)}
        else:
            body[n] = r.to_dict()
            ok += 1
    return JSONResponse(status_code=200 if ok else 503, content=body)


async def auth(request: Request, token: Optional[str] = Query(None)):
    if not settings.token:
        return
    supplied = token
    h = request.headers.get("authorization", "")
    if h.lower().startswith("bearer "):
        supplied = h[7:]
    supplied = supplied or request.headers.get("x-api-key")
    if not supplied or not secrets.compare_digest(supplied, settings.token):
        raise HTTPException(401, "invalid or missing token")


async def _poller():
    while True:
        await asyncio.sleep(settings.poll_interval)
        for h in hatches.values():  # sequential: be gentle on the radio
            try:
                await h.status()
            except Exception as e:
                log.debug("[%s] poll failed: %s", h.name, e)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    task = asyncio.create_task(_poller()) if settings.poll_interval > 0 and hatches else None
    for h in hatches.values():
        h.start()          # keep-alive connections (if HATCH_KEEP_CONNECTED)
    yield
    if task:
        task.cancel()
    await asyncio.gather(*(h.close() for h in hatches.values()), return_exceptions=True)


# Interactive API docs (/docs, /openapi.json) are off unless HATCH_DOCS=true,
# so nothing on the bridge is reachable without the token by default.
_DOCS = os.environ.get("HATCH_DOCS", "").lower() in ("1", "true", "yes", "on")
app = FastAPI(title="Hatch Rest Bridge", version="2.1.0", lifespan=lifespan,
              docs_url="/docs" if _DOCS else None, redoc_url=None,
              openapi_url="/openapi.json" if _DOCS else None)


@app.exception_handler(ConnectionError)
async def _conn_err(_req, exc):
    return JSONResponse(status_code=503, content={"error": "bluetooth", "detail": str(exc)})


@app.exception_handler(RuntimeError)
async def _rt_err(_req, exc):
    return JSONResponse(status_code=503, content={"error": "device", "detail": str(exc)})


# ---------------- global (declared before /{target} routes) ----------------

@app.get("/health", dependencies=[Depends(auth)])
async def health():
    return {"ok": True, "devices": {
        n: {"address": h.address, "label": settings.devices[n].label,
            "connected": h.connected,
            "rssi": h.rssi,
            "cached_state": h.last_state.to_dict() if h.last_state else None,
            "last_error": h.last_error}
        for n, h in hatches.items()}}


@app.get("/signal", dependencies=[Depends(auth)])
async def signal(fresh: bool = True):
    """Live signal strength of each connected unit (no Bluetooth scan needed)."""
    if fresh:
        # never let a slow kernel reply hold the response; fall back to the last reading
        try:
            await asyncio.wait_for(
                asyncio.gather(*(h.refresh_rssi() for h in hatches.values()), return_exceptions=True),
                timeout=4)
        except asyncio.TimeoutError:
            for h in hatches.values():
                h.rssi_note = h.rssi_note or "reading timed out"
    return {n: {"label": settings.devices[n].label, **h.signal()} for n, h in hatches.items()}


@app.get("/devices", dependencies=[Depends(auth)])
async def devices():
    return {n: {"address": c.address, "label": c.label,
                "scene_overrides": list(c.scenes)} for n, c in settings.devices.items()}


@app.get("/sounds", dependencies=[Depends(auth)])
async def sounds():
    return [s.name for s in Sound]


@app.get("/scenes", dependencies=[Depends(auth)])
async def list_scenes():
    return {
        "global": settings.scenes,
        "effective": {d: {s: settings.scene_for(d, s) for s in settings.all_scene_names()
                          if settings.scene_for(d, s) is not None}
                      for d in settings.devices},
    }


# ---------------- per-target ----------------

@app.get("/{target}/status", dependencies=[Depends(auth)])
async def status(target: str, cached: bool = False):
    async def op(_n, h: HatchRest):
        if cached and h.last_state:
            if h.last_error:  # don't hide a unit that has gone away
                raise ConnectionError(h.last_error)
            return h.last_state
        return await h.status()
    return await run_on(target, op)


@app.api_route("/{target}/identify", methods=ACTION, dependencies=[Depends(auth)])
async def identify(target: str):
    """Blink the light so you can tell which unit is which."""
    return await run_on(target, lambda _n, h: h.identify())


@app.api_route("/{target}/power/on", methods=ACTION, dependencies=[Depends(auth)])
async def power_on(target: str):
    return await run_on(target, lambda _n, h: h.power(True))


@app.api_route("/{target}/power/off", methods=ACTION, dependencies=[Depends(auth)])
async def power_off(target: str):
    return await run_on(target, lambda _n, h: h.power(False))


@app.api_route("/{target}/power/toggle", methods=ACTION, dependencies=[Depends(auth)])
async def power_toggle(target: str):
    async def op(_n, h: HatchRest):
        return await h.power(not (await h.status()).power)
    return await run_on(target, op)


@app.api_route("/{target}/sound/{name}", methods=ACTION, dependencies=[Depends(auth)])
async def sound(target: str, name: str):
    s = parse_sound(name)
    return await run_on(target, lambda _n, h: h.set_sound(s))


@app.api_route("/{target}/volume/up", methods=ACTION, dependencies=[Depends(auth)])
async def volume_up(target: str):
    async def op(_n, h: HatchRest):
        cur = h.last_state or await h.status()
        return await h.set_volume(cur.volume + pct_to_raw(settings.volume_step))
    return await run_on(target, op)


@app.api_route("/{target}/volume/down", methods=ACTION, dependencies=[Depends(auth)])
async def volume_down(target: str):
    async def op(_n, h: HatchRest):
        cur = h.last_state or await h.status()
        return await h.set_volume(cur.volume - pct_to_raw(settings.volume_step))
    return await run_on(target, op)


@app.api_route("/{target}/volume/{pct}", methods=ACTION, dependencies=[Depends(auth)])
async def volume(target: str, pct: float):
    raw = pct_to_raw(pct)
    return await run_on(target, lambda _n, h: h.set_volume(raw))


@app.api_route("/{target}/brightness/{pct}", methods=ACTION, dependencies=[Depends(auth)])
async def brightness(target: str, pct: float):
    raw = pct_to_raw(pct)
    return await run_on(target, lambda _n, h: h.set_light(brightness=raw))


@app.api_route("/{target}/color/{color}", methods=ACTION, dependencies=[Depends(auth)])
async def color(target: str, color: str, brightness: Optional[float] = None):
    rgb = (254, 254, 254) if color.lower() == "gradient" else parse_hex(color)
    lvl = pct_to_raw(brightness) if brightness is not None else None
    return await run_on(target, lambda _n, h: h.set_light(rgb=rgb, brightness=lvl))


@app.api_route("/{target}/light/off", methods=ACTION, dependencies=[Depends(auth)])
async def light_off(target: str):
    return await run_on(target, lambda _n, h: h.set_light(brightness=0))


# ---------------- scenes ----------------

def _apply_kwargs(spec: dict) -> dict:
    kw: dict = {}
    if "power" in spec:
        kw["power"] = bool(spec["power"])
    if "sound" in spec:
        kw["sound"] = parse_sound(str(spec["sound"]))
    if "volume" in spec:
        kw["volume"] = pct_to_raw(float(spec["volume"]))
    if "color" in spec:
        c = str(spec["color"])
        kw["rgb"] = (254, 254, 254) if c.lower() == "gradient" else parse_hex(c)
    if "brightness" in spec:
        kw["brightness"] = pct_to_raw(float(spec["brightness"]))
    return kw


@app.api_route("/{target}/scene/{name}", methods=ACTION, dependencies=[Depends(auth)])
async def scene(target: str, name: str):
    scene_name = name.lower()
    names = resolve(target)
    missing = [n for n in names if settings.scene_for(n, scene_name) is None]
    if len(missing) == len(names):
        raise HTTPException(404, f"no scene '{name}'. Defined: {settings.all_scene_names()}")

    async def op(n, h: HatchRest):
        spec = settings.scene_for(n, scene_name)
        if spec is None:
            raise LookupError(f"scene '{scene_name}' not defined for {n}")
        return await h.apply(**_apply_kwargs(spec))
    return await run_on(target, op)


# ---------------- full set ----------------

class StateIn(BaseModel):
    power: Optional[bool] = None
    sound: Optional[str] = None
    volume: Optional[float] = Field(None, ge=0, le=100)
    color: Optional[str] = None
    brightness: Optional[float] = Field(None, ge=0, le=100)


@app.post("/{target}/state", dependencies=[Depends(auth)])
async def set_state(target: str, body: StateIn):
    kw = _apply_kwargs(body.model_dump(exclude_none=True))
    return await run_on(target, lambda _n, h: h.apply(**kw))
