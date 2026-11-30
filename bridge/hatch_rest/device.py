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
        connect_timeout: float = 15.0,
        retries: int = 3,
    ):
        self.name = name
        self.address = address.upper() if address else None
        self.idle_disconnect = idle_disconnect
        self.connect_timeout = connect_timeout
        self.retries = retries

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
                    dev = self._device or await self._discover()
                    client = BleakClient(
                        dev,
                        timeout=self.connect_timeout,
                        disconnected_callback=self._on_disconnect,
                        **_BT_KW,
                    )
                    await client.connect()
                self._client = client
                log.debug("[%s] BLE connected (attempt %d)", self.name, attempt)
                return client
            except (BleakError, asyncio.TimeoutError, OSError, RuntimeError) as e:
                last_exc = e
                log.warning("[%s] connect attempt %d/%d failed: %s", self.name, attempt, self.retries, e)
                self._device = None  # force a rescan; BlueZ caches go stale
                await asyncio.sleep(1.0 * attempt)
        raise ConnectionError(f"[{self.name}] could not connect: {last_exc}")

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

    async def close(self) -> None:
        if self._idle_task:
            self._idle_task.cancel()
        async with self._lock:
            await self._disconnect()

    # ---------- primitives ----------

    async def _run(self, commands: list[str]) -> State:
        """Send commands over one connection and return fresh state."""
        try:
            state = await self._run_locked(commands)
        except ConnectionError as e:
            self.last_error = str(e)
            raise
        self.last_error = None
        return state

    async def _run_locked(self, commands: list[str]) -> State:
        async with self._lock:
            for attempt in (1, 2):
                try:
                    client = await self._ensure_connected()
                    for cmd in commands:
                        log.info("[%s] TX %s", self.name, cmd)
                        await client.write_gatt_char(CHAR_TX, cmd.encode(), response=True)
                        await asyncio.sleep(0.15)
                    if commands:
                        await asyncio.sleep(0.2)
                    raw = await client.read_gatt_char(CHAR_FEEDBACK)
                    self.last_state = parse_feedback(bytes(raw))
                    break
                except ConnectionError:
                    raise  # _ensure_connected already retried
                except (BleakError, asyncio.TimeoutError, OSError) as e:
                    log.warning("[%s] BLE op failed (attempt %d): %s", self.name, attempt, e)
                    await self._disconnect()
                    if attempt == 2:
                        raise ConnectionError(str(e)) from e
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
