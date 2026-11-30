"""Find nearby Hatch Rest units.

    python -m hatch_rest.scan                  # list what's in range
    python -m hatch_rest.scan --add CONFIG     # add any new ones to config.yaml as hatch1, hatch2...

Close the Hatch phone app first: each Rest allows only one connection and
won't advertise while the app holds it.
"""

import argparse
import asyncio
import sys
from pathlib import Path

import yaml
from bleak import BleakScanner
from bleak.exc import BleakDBusError, BleakError

from .device import _BT_KW, MANUFACTURER_ID


async def scan(timeout: float):
    found = await BleakScanner.discover(timeout=timeout, return_adv=True, **_BT_KW)
    hits = [(d, a) for d, a in found.values() if MANUFACTURER_ID in (a.manufacturer_data or {})]
    return sorted(hits, key=lambda x: -x[1].rssi)


def add_to_config(path: Path, addresses: list[str]) -> list[str]:
    data = (yaml.safe_load(path.read_text()) if path.exists() else None) or {}
    devices = data.get("devices") or {}
    known = {str((v["address"] if isinstance(v, dict) else v)).upper() for v in devices.values()}
    added = []
    i = 1
    for addr in addresses:
        if addr.upper() in known:
            continue
        while f"hatch{i}" in devices:
            i += 1
        devices[f"hatch{i}"] = {"address": addr.upper(), "label": f"Hatch {i}"}
        added.append(f"hatch{i}={addr}")
    if added:
        data["devices"] = devices
        path.write_text(yaml.safe_dump(data, sort_keys=False))
    return added


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--timeout", type=float, default=12)
    ap.add_argument("--add", metavar="CONFIG", type=Path, help="append new units to this config.yaml")
    args = ap.parse_args()

    print(f"Scanning {args.timeout:.0f}s for Hatch Rest units...")
    try:
        hits = asyncio.run(scan(args.timeout))
    except (BleakDBusError, BleakError, FileNotFoundError) as e:
        print(f"\nBluetooth isn't available: {e}\n"
              "The Bluetooth service (bluetoothd) isn't running or has no adapter. Check:\n"
              "  systemctl status bluetooth\n"
              "  journalctl -u bluetooth -b --no-pager | tail -30\n"
              "  bluetoothctl list\n"
              "  rfkill list\n"
              "  dmesg | grep -iE 'blue|hci|uart'", file=sys.stderr)
        sys.exit(2)
    if not hits:
        print("None found. Close the Hatch app on every phone and keep the Pi within ~10 m.")
        return
    for d, a in hits:
        print(f"  {d.address}  name={d.name!r}  rssi={a.rssi} dBm")

    if args.add:
        added = add_to_config(args.add, [d.address for d, _ in hits])
        print("Added: " + ", ".join(added) if added else "All found units already in config.")
        if added:
            print("Rename them in the config, then use /<name>/identify to tell which is which.")


if __name__ == "__main__":
    main()
