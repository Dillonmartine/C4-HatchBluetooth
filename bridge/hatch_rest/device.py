"""Bluetooth LE client for the Hatch Rest (1st gen).

Protocol (from Marcus-L/m4rcus.HatchBaby.Rest and kjoconnor/pyhatchbabyrest):
  * Commands are ASCII strings written to CHAR_TX:
      SI<xx>            power (01 on, 00 off)
      SN<xx>            sound id
      SV<xx>            volume (00-ff)
      SC<rr><gg><bb><ll> color + brightness (fe fe fe = gradient mode)
  * State is read from CHAR_FEEDBACK:
      [5]='C' [6..9]=r,g,b,brightness  [10]='S' [11]=sound [12]=volume
      [13]='P' [14]=power flags (top two bits set => off)

The device only accepts ONE BLE connection at a time, so this client
connects on demand, holds the link briefly so back-to-back commands are fast,
then drops it so the Hatch phone app can still connect.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import signal
import time
from dataclasses import asdict, dataclass
from enum import IntEnum
from typing import Optional

from bleak import BleakClient, BleakScanner
from bleak.backends.device import BLEDevice
from bleak.exc import BleakError

log = logging.getLogger("hatch_rest.device")

CHAR_TX = "02240002-5efd-47eb-9c1a-de53f7a2b232"
CHAR_FEEDBACK = "02260002-5efd-47eb-9c1a-de53f7a2b232"
MANUFACTURER_ID = 1076
GRADIENT = (254, 254, 254)


class Sound(IntEnum):
    none = 0
    stream = 2
    noise = 3      # white noise
    dryer = 4
    ocean = 5
    wind = 6
    rain = 7
    bird = 9
    crickets = 10
    brahms = 11
    twinkle = 13
    rockabye = 14


@dataclass
class State:
    power: bool
    red: int
    green: int
    blue: int
    brightness: int   # 0-255
    sound: str
    sound_id: int
    volume: int       # 0-255 raw
    gradient: bool

    def to_dict(self) -> dict:
        d = asdict(self)
        d["volume_pct"] = round(self.volume * 100 / 255)
        d["brightness_pct"] = round(self.brightness * 100 / 255)
        return d


def parse_feedback(raw: bytes) -> State:
    if len(raw) < 15 or raw[5] != 0x43 or raw[10] != 0x53 or raw[13] != 0x50:
        raise ValueError(f"Unexpected feedback payload: {raw.hex()}")
    r, g, b, lvl = raw[6], raw[7], raw[8], raw[9]
    sid = raw[11]
    try:
        sname = Sound(sid).name
    except ValueError:
        sname = f"unknown_{sid}"
    return State(
        power=not bool(raw[14] & 0xC0),
        red=r, green=g, blue=b, brightness=lvl,
        sound=sname, sound_id=sid,
        volume=raw[12],
        gradient=(r, g, b) == GRADIENT,
    )


async def _run_tool(cmd: str, args: tuple, timeout: float) -> str:
    """Run a Bluetooth CLI tool non-interactively. Never inherits stdin (the
    interactive tools can wait on it) and always kills the process on timeout,
    so a stuck call can't pile up. Returns '' on any failure."""
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            cmd, *args, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            start_new_session=True)          # own process group, so we can kill all of it
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        return out.decode(errors="replace")
    except asyncio.TimeoutError:
        log.debug("%s %s timed out after %ss", cmd, " ".join(args), timeout)
        return "__TIMEOUT__"
    except Exception as e:  # missing binary, permissions
        log.debug("%s %s failed: %s", cmd, " ".join(args), e)
        return ""
    finally:
        if proc is not None and proc.returncode is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=2)
            except Exception:
                pass


async def bluetoothctl(*args: str, timeout: float = 8.0) -> str:
    out = await _run_tool("bluetoothctl", args, timeout)
    return "" if out == "__TIMEOUT__" else out


async def release_stale(address: str, name: str = "") -> bool:
    """If BlueZ still holds a connection to `address` that we don't own, drop it.
    A Hatch accepts one connection, so a leftover link locks everyone out."""
    if not address:
        return False
    info = await bluetoothctl("info", address)
    if "Connected: yes" not in info:
        return False
    log.warning("[%s] BlueZ still holds a connection to %s that the bridge doesn't own; releasing it",
                name, address)
    await bluetoothctl("disconnect", address)
    return True


async def btmgmt(*args: str, timeout: float = 3.0) -> str:
    """Run btmgmt; returns its output, '' on failure, or '__TIMEOUT__'."""
    return await _run_tool("btmgmt", args, timeout)


_RSSI_RE = re.compile(r"RSSI\s*[:=]?\s*(-?\d+)", re.I)


def _is_random_address(address: str) -> bool:
    # LE random static addresses have the two most significant bits set (C0-FF)
    try:
        return int(address.split(":")[0], 16) >= 0xC0
    except ValueError:
        return False


async def link_rssi(address: str) -> tuple[int | None, str | None]:
    """RSSI of an *established* LE link (works while connected, unlike scanning).
    Uses the kernel mgmt 'Get Connection Information' via btmgmt.
    Returns (rssi, None) or (None, reason)."""
    index = []
    if _ADAPTER and _ADAPTER.startswith("hci") and _ADAPTER[3:].isdigit():
        index = ["--index", _ADAPTER[3:]]
    types = ["2", "1"] if _is_random_address(address) else ["1", "2"]   # 2 = LE random, 1 = LE public
    last = ""
    for t in types:
        out = await btmgmt(*index, "conn-info", "-t", t, address)
        if out == "__TIMEOUT__":
            return None, "btmgmt timed out"          # don't try the other type; it would hang too
        m = _RSSI_RE.search(out)
        if m:
            return int(m.group(1)), None
        last = out.strip().splitlines()[-1] if out.strip() else ""
    if "Permission Denied" in last or "permission" in last.lower() or "not permitted" in last.lower():
        return None, "needs CAP_NET_ADMIN (see hatch-rest.service)"
    if not last:
        return None, "btmgmt unavailable"
    return None, last[:120]


def describe(e: BaseException, timeout: float | None = None) -> str:
    """Readable reason even for exceptions with no message (e.g. timeouts)."""
    if isinstance(e, asyncio.TimeoutError) or type(e).__name__ == "TimeoutError":
        return f"connect timed out{f' after {timeout:g}s' if timeout else ''} (out of range, or Hatch app connected?)"
    msg = str(e).strip()
    return f"{type(e).__name__}: {msg}" if msg else type(e).__name__


def _quality(rssi: Optional[int]) -> Optional[str]:
    if rssi is None:
        return None
    if rssi >= -60: return "excellent"
    if rssi >= -75: return "good"
    if rssi >= -85: return "fair"
    if rssi >= -95: return "weak"
    return "unusable"


def find_hatch(adv_devices) -> Optional[BLEDevice]:
    for dev, adv in adv_devices.values():
        if MANUFACTURER_ID in (adv.manufacturer_data or {}):
            return dev
    return None


# BlueZ handles one *connection attempt* per adapter at a time; concurrent
# connects fail with "Operation already in progress". Serialize connects
# across all devices (commands on established links still run in parallel).
_CONNECT_LOCK = asyncio.Lock()

# Optional: use a specific BlueZ adapter (e.g. "hci1" for a USB dongle).
_ADAPTER = os.environ.get("HATCH_ADAPTER") or None
_BT_KW = {"adapter": _ADAPTER} if _ADAPTER else {}


class HatchRest:
    def __init__(
        self,
        address: Optional[str] = None,
        name: str = "hatch",
        idle_disconnect: float = 5.0,
        connect_timeout: float = 10.0,
        retries: int = 2,
        keep_connected: bool = False,
        op_deadline: float = 25.0,
        cooldown: float = 5.0,
        keepalive_interval: float = 30.0,
    ):
        self.name = name
        self.address = address.upper() if address else None
        self.idle_disconnect = idle_disconnect
        self.connect_timeout = connect_timeout
        self.retries = retries
        # keep_connected: hold the BLE link open and reconnect in the background, so
        # commands are a single write (~100 ms) instead of scan+connect (seconds).
        # Trade-off: the Hatch phone app can't connect to this unit while held.
        self.keep_connected = keep_connected
        self.op_deadline = op_deadline          # max time any one request may take
        self.cooldown = cooldown                # after a failure, fail fast for this long
        self.keepalive_interval = keepalive_interval
        self._down_until = 0.0
        self._keepalive_task: Optional[asyncio.Task] = None
        self.rssi: Optional[int] = None          # signal of the live link, dBm
        self.rssi_note: Optional[str] = None     # why rssi is unavailable
        self.rssi_at: float = 0.0

        self._device: Optional[BLEDevice] = None
        self._client: Optional[BleakClient] = None
        self._lock = asyncio.Lock()
        self._idle_task: Optional[asyncio.Task] = None
        self.last_state: Optional[State] = None
        self.last_error: Optional[str] = None   # set when the last BLE op failed

    # ---------- connection management ----------

    async def _discover(self) -> BLEDevice:
        if self.address:
            dev = await BleakScanner.find_device_by_address(
                self.address, timeout=self.connect_timeout, **_BT_KW
            )
        else:
            found = await BleakScanner.discover(
                timeout=self.connect_timeout, return_adv=True, **_BT_KW
            )
            dev = find_hatch(found)
        if dev is None:
            raise RuntimeError(
                f"[{self.name}] Hatch Rest {self.address or ''} not found. Is it powered, "
                "in range, and not connected to the Hatch phone app?"
            )
        self._device = dev
        self.address = dev.address
        log.info("[%s] found %s (%s)", self.name, dev.address, dev.name)
        return dev

    def _on_disconnect(self, _client: BleakClient) -> None:
        log.debug("BLE disconnected")
        self._client = None

    async def _ensure_connected(self) -> BleakClient:
        if self._client and self._client.is_connected:
            return self._client
        last_exc: Exception | None = None
        for attempt in range(1, self.retries + 1):
            try:
                async with _CONNECT_LOCK:
                    dev = self._device or await self._discover()   # cached device = no scan
                    client = BleakClient(
                        dev,
                        timeout=self.connect_timeout,
                        disconnected_callback=self._on_disconnect,
                        **_BT_KW,
                    )
                    try:
                        await client.connect()
                    except BaseException:
                        # failed or abandoned (deadline): BlueZ may still complete this
                        # connection in the background, so tear it down explicitly
                        asyncio.create_task(self._cleanup_attempt(client))
                        raise
                self._client = client
                log.debug("[%s] BLE connected (attempt %d)", self.name, attempt)
                return client
            except (BleakError, asyncio.TimeoutError, OSError, RuntimeError) as e:
                last_exc = e
                log.warning("[%s] connect attempt %d/%d failed: %s", self.name, attempt, self.retries,
                            describe(e, self.connect_timeout))
                self._device = None  # next attempt rescans; BlueZ caches go stale
                await release_stale(self.address, self.name)
                if attempt < self.retries:
                    await asyncio.sleep(0.5)
        raise ConnectionError(f"[{self.name}] could not connect: {describe(last_exc, self.connect_timeout)}")

    def _schedule_idle_disconnect(self) -> None:
        if self._idle_task:
            self._idle_task.cancel()
        if self.idle_disconnect <= 0:
            return
        self._idle_task = asyncio.create_task(self._idle_disconnect())

    async def _idle_disconnect(self) -> None:
        try:
            await asyncio.sleep(self.idle_disconnect)
            async with self._lock:
                await self._disconnect()
        except asyncio.CancelledError:
            pass

    async def _disconnect(self) -> None:
        if self._client:
            try:
                await self._client.disconnect()
            except BleakError:
                pass
            self._client = None

    async def _cleanup_attempt(self, client) -> None:
        try:
            await asyncio.wait_for(client.disconnect(), timeout=5)
        except BaseException:
            pass
        await release_stale(self.address, self.name)

    def start(self) -> None:
        """Begin background keep-alive (only in keep_connected mode)."""
        if self.keep_connected and not self._keepalive_task:
            self._keepalive_task = asyncio.create_task(self._keepalive())

    async def _keepalive(self) -> None:
        # Connect up front, re-connect after drops, and read state periodically
        # (which also keeps the cached state fresh for Control4's polling).
        await release_stale(self.address, self.name)   # leftover from a previous run?
        while True:
            try:
                if time.monotonic() >= self._down_until:
                    # background (re)connects may queue behind the other unit's connect,
                    # so give them a full scan+connect budget per attempt
                    budget = max(self.op_deadline, (2 * self.connect_timeout + 1) * self.retries + 5)
                    await self._run([], deadline=budget)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # logged by _run; keep going
                log.debug("[%s] keepalive: %s", self.name, e)
            connected = bool(self._client and self._client.is_connected)
            if connected:
                await self.refresh_rssi()
            wait = self.keepalive_interval if connected else max(1.0, self._down_until - time.monotonic())
            await asyncio.sleep(wait)

    async def refresh_rssi(self) -> Optional[int]:
        if not self.connected:
            self.rssi, self.rssi_note = None, "not connected"
            return None
        rssi, note = await link_rssi(self.address)
        if rssi is not None:
            self.rssi, self.rssi_note, self.rssi_at = rssi, None, time.monotonic()
        else:
            self.rssi_note = note        # keep the last good reading; rssi_age_s shows how old
            if not self.rssi_at:
                self.rssi = None
        return self.rssi

    def signal(self) -> dict:
        age = round(time.monotonic() - self.rssi_at) if self.rssi_at else None
        return {"connected": self.connected, "rssi": self.rssi, "rssi_age_s": age,
                "quality": _quality(self.rssi), "note": self.rssi_note}

    @property
    def connected(self) -> bool:
        return bool(self._client and self._client.is_connected)

    async def close(self) -> None:
        if self._idle_task:
            self._idle_task.cancel()
        if self._keepalive_task:
            self._keepalive_task.cancel()
            self._keepalive_task = None
        async with self._lock:
            await self._disconnect()

    # ---------- primitives ----------

    async def _run(self, commands: list[str], deadline: Optional[float] = None) -> State:
        """Send commands over one connection and return fresh state.

        Fails fast instead of hanging: a request never takes longer than
        op_deadline, and after a failure the unit is skipped (immediate error)
        for `cooldown` seconds so a dead unit can't stall its neighbour.
        """
        now = time.monotonic()
        if now < self._down_until and not self.connected:
            raise ConnectionError(
                f"[{self.name}] unreachable ({self.last_error}); retrying in {int(self._down_until - now) + 1}s")
        try:
            limit = deadline or self.op_deadline
            state = await asyncio.wait_for(self._run_locked(commands), timeout=limit)
        except asyncio.TimeoutError:
            self.last_error = f"[{self.name}] no response within {limit:g}s (out of range or Hatch app connected?)"
            self._down_until = time.monotonic() + self.cooldown
            asyncio.create_task(self._disconnect())
            raise ConnectionError(self.last_error)
        except ConnectionError as e:
            self.last_error = str(e)
            self._down_until = time.monotonic() + self.cooldown
            raise
        self.last_error = None
        self._down_until = 0.0
        return state

    async def _run_locked(self, commands: list[str]) -> State:
        async with self._lock:
            for attempt in (1, 2):
                try:
                    client = await self._ensure_connected()
                    for cmd in commands:
                        log.info("[%s] TX %s", self.name, cmd)
                        await client.write_gatt_char(CHAR_TX, cmd.encode(), response=True)
                        if len(commands) > 1:
                            await asyncio.sleep(0.05)
                    if commands:
                        await asyncio.sleep(0.1)   # let the Hatch update its feedback
                    raw = await client.read_gatt_char(CHAR_FEEDBACK)
                    self.last_state = parse_feedback(bytes(raw))
                    break
                except ConnectionError:
                    raise  # _ensure_connected already retried
                except (BleakError, asyncio.TimeoutError, OSError) as e:
                    log.warning("[%s] BLE op failed (attempt %d): %s", self.name, attempt, describe(e))
                    await self._disconnect()
                    if attempt == 2:
                        raise ConnectionError(f"[{self.name}] {describe(e)}") from e
            if not self.keep_connected:
                self._schedule_idle_disconnect()
            return self.last_state

    # ---------- public API ----------

    async def status(self) -> State:
        return await self._run([])

    async def power(self, on: bool) -> State:
        return await self._run([f"SI{1 if on else 0:02x}"])

    async def set_sound(self, sound: Sound) -> State:
        return await self._run([f"SN{int(sound):02x}"])

    async def set_volume(self, raw: int) -> State:
        return await self._run([f"SV{_clamp(raw):02x}"])

    async def set_light(
        self,
        rgb: Optional[tuple[int, int, int]] = None,
        brightness: Optional[int] = None,
    ) -> State:
        cur = self.last_state or await self.status()
        r, g, b = rgb if rgb else (cur.red, cur.green, cur.blue)
        lvl = cur.brightness if brightness is None else brightness
        return await self._run([_color_cmd(r, g, b, lvl)])

    async def apply(
        self,
        power: Optional[bool] = None,
        sound: Optional[Sound] = None,
        volume: Optional[int] = None,
        rgb: Optional[tuple[int, int, int]] = None,
        brightness: Optional[int] = None,
    ) -> State:
        """Set several things in one BLE session (used by scenes)."""
        cmds: list[str] = []
        if power is not None:
            cmds.append(f"SI{1 if power else 0:02x}")
        if rgb is not None or brightness is not None:
            cur = self.last_state or await self.status()
            r, g, b = rgb if rgb else (cur.red, cur.green, cur.blue)
            lvl = cur.brightness if brightness is None else brightness
            cmds.append(_color_cmd(r, g, b, lvl))
        if sound is not None:
            cmds.append(f"SN{int(sound):02x}")
        if volume is not None:
            cmds.append(f"SV{_clamp(volume):02x}")
        return await self._run(cmds)

    async def identify(self, flashes: int = 3) -> State:
        """Blink the light so you can tell which physical unit this is."""
        before = await self.status()
        for _ in range(flashes):
            await self._run([_color_cmd(255, 255, 255, 255)])
            await asyncio.sleep(0.4)
            await self._run([_color_cmd(0, 0, 0, 0)])
            await asyncio.sleep(0.4)
        return await self._run([_color_cmd(before.red, before.green, before.blue, before.brightness)])


def _clamp(v: int) -> int:
    return max(0, min(255, int(v)))


def _color_cmd(r: int, g: int, b: int, lvl: int) -> str:
    return "SC" + "".join(f"{_clamp(x):02x}" for x in (r, g, b, lvl))
