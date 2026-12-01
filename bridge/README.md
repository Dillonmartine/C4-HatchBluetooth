# Bridge: Hatch Rest (Gen 1) → HTTP, on a Raspberry Pi

Runs on a Pi, talks to one or more Hatch Rest units over the Pi's built-in
Bluetooth, and exposes a small local HTTP API for Control4, Home Assistant, curl and so on.
No Hatch cloud involved.

```
Control4 / HA / curl ──HTTP──▶ Pi (hatch-rest) ──BLE──▶ Hatch Rest "nursery"
                                               └─BLE──▶ Hatch Rest "big-girl-room"
```

## Hardware
- Any Pi with onboard Bluetooth (Zero 2 W, 3B+, 4, 5) on Raspberry Pi OS (32- or 64-bit) Bookworm or later. Not ARMv6 boards like the original Pi Zero W or Pi 1.
- **Range:** the Pi needs a decent signal to *every* unit, roughly 10 m through a wall or two. If the two rooms are far apart, run a second Pi with the same app (see "Rooms far apart" below).

## Install
```bash
scp -r hatch-rest-control4/bridge pi@<pi>:~/hatch-bridge
ssh pi@<pi>
cd hatch-bridge && sudo ./install.sh
```
**Close the Hatch app on every phone first.** Each Rest accepts only one Bluetooth connection, and the scan won't see a unit while an app is connected to it.

The installer:
- installs bluez
- creates a locked-down `hatch` system user
- builds a venv in `/opt/hatch-rest`
- generates an API token
- scans for units and writes `/etc/hatch-rest/config.yaml` with each one found (`hatch1`, `hatch2`, …)
- starts the `hatch-rest` systemd service

## Name your units
1. `curl "http://<pi>:8080/hatch1/identify?token=…"`. That unit blinks white three times.
2. Rename it in `/etc/hatch-rest/config.yaml`:
   ```yaml
   devices:
     nursery:
       address: AA:BB:CC:DD:EE:01
       label: Nursery
     big-girl-room:
       address: AA:BB:CC:DD:EE:02
       label: Big girl room
       scenes:              # optional per-room tweaks, merged over the global scene
         bedtime: { volume: 25, color: 3355ff }
   ```
3. Restart: `sudo systemctl restart hatch-rest`.

To add a unit later, run `sudo /opt/hatch-rest/venv/bin/python -m hatch_rest.scan` and paste the new address into the config.

## API
URLs are `/{target}/<action>`, where `target` is one of:
- a device name: `/nursery/...`
- a comma list: `/nursery,big-girl-room/...`
- `all`: `/all/...`

**Every endpoint requires the token**, including `/health` and `/signal`. Send it as `?token=…`, `Authorization: Bearer …`, or `X-API-Key: …`. Action endpoints accept **GET or POST**. Volume and brightness are **percent**.

| Endpoint | What it does |
|---|---|
| `GET /health` | Lists devices, connection status, signal and last-known state |
| `GET /devices` `GET /scenes` `GET /sounds` | Config info (`/scenes` shows each device's effective merged scenes) |
| `GET /{t}/status[?cached=true]` | Read state |
| `/{t}/identify` | Blink the light to find which unit is which |
| `/{t}/power/on` `/off` `/toggle` | Master power |
| `/{t}/sound/{name}` | `none stream noise dryer ocean wind rain bird crickets brahms twinkle rockabye` (aliases: `white-noise`, `lullaby`, `off`) |
| `/{t}/volume/{0-100}` `/{t}/volume/up` `/{t}/volume/down` | Volume |
| `/{t}/color/{hex}[?brightness=pct]` `/{t}/color/gradient` | Light color |
| `/{t}/brightness/{0-100}` `/{t}/light/off` | Light level (keeps the current color) |
| `/{t}/scene/{name}` | Apply a scene in one Bluetooth session per unit |
| `POST /{t}/state` | JSON `{"power":true,"sound":"noise","volume":35,"color":"ff6a00","brightness":10}` |
| `GET /docs` | Swagger UI. Off by default; set `HATCH_DOCS=true` to enable |

**Responses:**
- A single device returns its state.
- A multi-device target returns `{"nursery": {...}, "big-girl-room": {...}}`. If one unit fails, its entry is `{"error": …}` and the rest still apply. The response is HTTP 200 if any unit succeeded and 503 if all failed.

```bash
TOKEN=...; PI=http://192.168.1.50:8080
curl "$PI/all/scene/bedtime?token=$TOKEN"
curl "$PI/nursery/volume/40?token=$TOKEN"
curl -X POST -H "Authorization: Bearer $TOKEN" "$PI/big-girl-room/power/off"
```

## Control4
See the [top-level README](../README.md#control4-drivers) for the Control4 drivers in `control4/`. The bridge's own URL API (below) also works with any generic HTTP driver.

## Signal strength (while running)
```bash
curl -s -H "Authorization: Bearer $TOKEN" http://<pi>:8080/signal
# {"nursery": {"connected": true, "rssi": -72, "quality": "good", ...}, "big-girl-room": {...}}
```
- **How it's read:** the bridge asks the kernel's Bluetooth management interface directly (the same request as `btmgmt conn-info`), so it works while the bridge is connected and doesn't depend on an external tool. A scan can't see a connected Hatch.
- **Where it shows:** `/health` also shows each unit's last `rssi`. The keep-alive refreshes it every `HATCH_KEEPALIVE_INTERVAL` seconds.
- **Quality bands:**

  | Band | RSSI |
  |---|---|
  | excellent | -60 or better |
  | good | down to -75 |
  | fair | down to -85 |
  | weak | down to -95 |
  | unusable | below -95 |

- **Permission:** this needs `CAP_NET_ADMIN`, which the systemd unit grants (`AmbientCapabilities=CAP_NET_ADMIN`). Remove those two lines from `hatch-rest.service` if you'd rather not grant it. Everything else still works, and `rssi` just shows `null` with a note.
- **By hand:** `sudo btmgmt conn-info -t 2 <MAC>`. `-t 2` means an LE random address, which Hatch units use.

## Speed: stay-connected mode
By default (`HATCH_KEEP_CONNECTED=true`), the bridge **holds each Hatch's Bluetooth link open** and reconnects on its own if it drops. A command is then a single write, about 0.1–0.2 s, instead of a scan and connect that takes several seconds.

The link is also checked every `HATCH_KEEPALIVE_INTERVAL` seconds, which keeps the cached state fresh. So Control4's *Cached* polling also notices changes made with the Hatch's own button.

**Trade-off:** each Hatch accepts one Bluetooth connection, so **the Hatch phone app can't connect** to a unit while the bridge holds it. If you still use the app, set `HATCH_KEEP_CONNECTED=false`. The bridge then connects per command, which is slower.

**Leftover connections are released automatically.** A Hatch accepts one connection. If the Pi's Bluetooth service (BlueZ) is still holding a link from an earlier run or an abandoned attempt, the unit refuses new connections. The bridge checks for that at start-up and after any failed attempt, and releases it (`bluetoothctl disconnect`). The log shows `BlueZ still holds a connection … releasing it`. To check by hand: `bluetoothctl info <MAC> | grep Connected`.

**An unreachable unit never hangs requests:**
- A request gives up after at most `HATCH_OP_DEADLINE` seconds (default 25) with a clear 503.
- For the next `HATCH_COOLDOWN` seconds (default 5), requests for that unit fail immediately while it keeps retrying in the background.
- A connected neighbour is never held up by a dead unit.

## Behavior notes
- **Multiple units:** each one gets its own connection. Connection *setup* takes turns, because BlueZ errors on simultaneous connects. After that, commands to both run in parallel. An `/all/...` call usually takes a second or two.
- **One connection per unit:** after a command the bridge holds that unit's link for `HATCH_IDLE_DISCONNECT` seconds (default 5), then releases it so the phone app can connect.
- **Volume scale:** the device uses 0–255 internally, and the API maps 0–100 % onto it. Raw values are in `status`.
- **No onboard schedules** on Gen 1. Do timing in Control4.
- **Security:** Bluetooth on this device has no pairing or authentication, so anyone in radio range can control it. The HTTP side is token-protected, but the token travels in plain HTTP. Keep the Pi on a trusted or IoT VLAN, and don't port-forward it.

## Rooms far apart
If one Pi can't reach both units reliably, install this app on a second Pi near the other room, with only that unit in its config. Then point Control4 at each Pi separately. A cheap USB Bluetooth dongle with an antenna on the existing Pi is the other option. Set `HATCH_ADAPTER=hci1` in the env file if you go that route.

## Troubleshooting
**`Failed to activate service 'org.bluez': timed out`, or "Bluetooth is not working"**: the OS Bluetooth stack is down, not the bridge.
```bash
systemctl status bluetooth            # should be active (running)
bluetoothctl list                     # should list a Controller
rfkill list                           # Bluetooth must not be "Soft blocked: yes"
dmesg | grep -iE 'blue|hci|uart'
```
Common causes:
- **The `bluetooth` service is masked or failed:** `sudo systemctl unmask bluetooth && sudo systemctl enable --now bluetooth`.
- **The onboard radio is disabled in `/boot/firmware/config.txt`:** remove `dtoverlay=disable-bt`, then reboot.
- **The onboard radio isn't attached:** `sudo apt install pi-bluetooth && sudo reboot`.
- **Soft-blocked:** `sudo rfkill unblock bluetooth`.
- **No Bluetooth hardware:** e.g. a Pi 4 Compute Module without wireless, or a non-Pi box. Plug in a USB dongle.

**Other issues:**
```bash
journalctl -u hatch-rest -f                       # logs are prefixed [nursery], [big-girl-room]
sudo /opt/hatch-rest/venv/bin/python -m hatch_rest.scan     # shows RSSI per unit; below about -85 dBm is unreliable
bluetoothctl show                                  # adapter powered?  (rfkill unblock bluetooth)
sudo systemctl restart bluetooth hatch-rest
```
- *"not found"* on one unit: a phone app is connected to it, it's out of range, or it's unplugged.
- Pi Zero 2 W / Pi 3 share one radio between Wi-Fi and Bluetooth. Use Ethernet if Bluetooth is flaky.

## Dev
From this folder, `python tests/test_api.py` simulates two units: routing, `all`, per-device scene overrides, identify, partial failure, and checking that connects never overlap.

Protocol credit: Marcus-L/m4rcus.HatchBaby.Rest and kjoconnor/pyhatchbabyrest.
