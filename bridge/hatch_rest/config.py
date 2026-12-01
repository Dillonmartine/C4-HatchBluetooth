from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
RESERVED = {"all", "health", "devices", "scenes", "sounds", "docs", "redoc", "openapi.json"}
MAC_RE = re.compile(r"^([0-9A-F]{2}:){5}[0-9A-F]{2}$")


@dataclass
class DeviceConfig:
    name: str
    address: str
    label: str = ""
    scenes: dict = field(default_factory=dict)   # per-device overrides


@dataclass
class Settings:
    host: str = "0.0.0.0"
    port: int = 8080
    token: str | None = None
    idle_disconnect: float = 5.0
    connect_timeout: float = 10.0
    keep_connected: bool = True
    op_deadline: float = 25.0
    cooldown: float = 5.0
    keepalive_interval: float = 30.0
    volume_step: int = 10
    poll_interval: float = 0.0
    config_file: Path = Path("/etc/hatch-rest/config.yaml")
    devices: dict[str, DeviceConfig] = field(default_factory=dict)
    scenes: dict = field(default_factory=dict)

    def scene_for(self, device: str, scene: str) -> dict | None:
        """Global scene merged with the device's override (override wins)."""
        base = self.scenes.get(scene)
        override = self.devices[device].scenes.get(scene)
        if base is None and override is None:
            return None
        return {**(base or {}), **(override or {})}

    def all_scene_names(self) -> list[str]:
        names = set(self.scenes)
        for d in self.devices.values():
            names |= set(d.scenes)
        return sorted(names)


def _env(name: str, default=None):
    v = os.environ.get(name)
    return v if v not in (None, "") else default


def _key(k) -> str:
    # YAML 1.1 turns bare on/off/yes/no into booleans; map them back.
    if k is True:
        return "on"
    if k is False:
        return "off"
    return str(k).lower()


def _lower_keys(d) -> dict:
    return {_key(k): v for k, v in (d or {}).items()}


def parse_config(data: dict) -> tuple[dict[str, DeviceConfig], dict]:
    devices: dict[str, DeviceConfig] = {}
    for raw_name, spec in (data.get("devices") or {}).items():
        name = _key(raw_name)
        if not NAME_RE.match(name) or name in RESERVED:
            raise ValueError(f"invalid device name '{raw_name}' (a-z, 0-9, - _; not {sorted(RESERVED)})")
        if isinstance(spec, str):
            spec = {"address": spec}
        addr = str(spec.get("address", "")).upper()
        if not MAC_RE.match(addr):
            raise ValueError(f"device '{name}': address '{addr}' is not a MAC like AA:BB:CC:DD:EE:FF")
        if any(d.address == addr for d in devices.values()):
            raise ValueError(f"device '{name}': address {addr} is used twice")
        devices[name] = DeviceConfig(
            name=name, address=addr, label=str(spec.get("label", name)),
            scenes=_lower_keys(spec.get("scenes")),
        )
    return devices, _lower_keys(data.get("scenes"))


def load_settings() -> Settings:
    s = Settings(
        host=_env("HATCH_HOST", "0.0.0.0"),
        port=int(_env("HATCH_PORT", 8080)),
        token=_env("HATCH_TOKEN"),
        idle_disconnect=float(_env("HATCH_IDLE_DISCONNECT", 5)),
        connect_timeout=float(_env("HATCH_CONNECT_TIMEOUT", 10)),
        keep_connected=str(_env("HATCH_KEEP_CONNECTED", "true")).lower() in ("1", "true", "yes", "on"),
        op_deadline=float(_env("HATCH_OP_DEADLINE", 25)),
        cooldown=float(_env("HATCH_COOLDOWN", 5)),
        keepalive_interval=float(_env("HATCH_KEEPALIVE_INTERVAL", 30)),
        volume_step=int(_env("HATCH_VOLUME_STEP", 10)),
        poll_interval=float(_env("HATCH_POLL_INTERVAL", 0)),
        config_file=Path(_env("HATCH_CONFIG_FILE", "/etc/hatch-rest/config.yaml")),
    )
    if s.config_file.exists():
        s.devices, s.scenes = parse_config(yaml.safe_load(s.config_file.read_text()) or {})

    # Back-compat: single device via env var
    legacy = _env("HATCH_ADDRESS")
    if legacy and not s.devices:
        s.devices = {"hatch": DeviceConfig(name="hatch", address=legacy.upper(), label="Hatch")}
    return s
