# Hatch Rest (Gen 1) for Control4

Local control of 1st-generation **Hatch Rest** sound machines and nightlights from **Control4**. A Raspberry Pi talks to the units over Bluetooth, and nothing goes through the Hatch cloud.

![Panel on a touchscreen](docs/images/panel-tablet.png)

```
Control4 Navigator ──▶ Control4 controller (driver) ──HTTP──▶ Raspberry Pi bridge ──Bluetooth──▶ Hatch Rest
```

> Not affiliated with or endorsed by Hatch Baby, Inc. "Hatch" and "Hatch Rest" are trademarks of their owner. This project works with the 1st-gen Bluetooth Rest only. Wi-Fi models (Rest 2nd gen, Rest+, Restore) use a different, cloud-based protocol.

## What's here

| Folder | What it is |
|---|---|
| [`bridge/`](bridge/) | Python service for the Pi. It talks Bluetooth LE to one or more Hatch Rest units and exposes a small token-protected HTTP API. Includes installer, systemd unit, scenes and multi-device support. |
| [`control4/panel/`](control4/panel/) | **Panel driver (recommended).** Each Hatch is one tile in its room. Tapping it opens a full-screen control panel with power, volume, sound, brightness, color and scenes. |
| [`control4/light/`](control4/light/) | **Light driver (alternative).** Each Hatch appears as a color light: on/off, brightness and color, with Sound and Volume under Extras. Works with keypads and Lighting Scenes. |
| [`control4/dist/`](control4/dist/) | Pre-built `.c4z` files ready to add in Composer. |

## Quick start

### 1. Bridge (Raspberry Pi)

**Hardware:**
- Any Pi with working Bluetooth. A Zero 2 W is plenty, and a USB Bluetooth dongle works too.
- Raspberry Pi OS, 32- or 64-bit, Bookworm or later. ARMv6 boards (original Pi Zero W, Pi 1) aren't supported, because a dependency has no prebuilt package for them.
- Place the Pi within about 10 m of the Hatch units.

**Install:**
```bash
scp -r bridge pi@<pi-address>:~/hatch-bridge
ssh pi@<pi-address>
cd hatch-bridge && sudo ./install.sh
```
Close the Hatch app on every phone first. Each unit allows only one Bluetooth connection, so the Pi can't find a unit while an app holds it.

**What the installer does:**
- checks that Bluetooth works
- creates a locked-down `hatch` service user
- generates an API token in `/etc/hatch-rest/hatch-rest.env`
- finds your units and writes `/etc/hatch-rest/config.yaml`
- starts the `hatch-rest` service

**Name your units:**
1. Run `curl "http://<pi>:8080/hatch1/identify?token=<TOKEN>"`. That unit blinks.
2. Rename it in `config.yaml`, e.g. `nursery`.
3. Run `sudo systemctl restart hatch-rest`.

By default the bridge **stays connected** to each Hatch, so commands are near-instant (~0.1–0.2 s). The catch is that the Hatch phone app can't connect while the bridge holds a unit. Set `HATCH_KEEP_CONNECTED=false` if you still need the app.

Full details are in [`bridge/README.md`](bridge/README.md): API, scenes, speed settings, troubleshooting and Bluetooth range.

### 2. Control4 drivers

1. Copy a `.c4z` from [`control4/dist/`](control4/dist/) into `Documents\Control4\Drivers` on the Composer PC. Keep the panel driver's file name exactly `hatch_rest_panel.c4z`, because its tile icons are loaded by that name.
2. In Composer Pro, add **one driver per Hatch** to its room.
3. Set these properties:
   - **Bridge IP Address**
   - **API Token**: from `/etc/hatch-rest/hatch-rest.env` on the Pi
   - **Hatch Device Name**: e.g. `nursery`
4. Click **Test Connection**. Status should read *Online*.
5. **Refresh Navigators.**

## Control4 drivers

### Panel driver: `hatch_rest_panel.c4z`

| | |
|---|---|
| Room tile | One tile per Hatch; the icon shows on or off |
| Panel | Power, volume slider, 12 sound tiles, brightness, color swatches, bridge scenes |
| Layout | Fills the screen without scrolling on touchscreens, tablets and phones, in landscape or portrait |
| Away from home | The panel opens through Navigator's own controller connection (`controller://…`) and talks to the driver through Navigator's JavaScript bridge, so it works wherever the Control4 app works |
| Security | The bridge token stays inside the driver and never reaches the page |
| Errors | Shown in the panel only as an Online/Offline dot; the details go to the Lua log and the **Status** property |
| Programming | Turn On/Off/Toggle, Set Volume, Volume Up/Down, Set Brightness, Set Color, Set Sound, Run Scene, Identify; variables `POWER`, `BRIGHTNESS`, `VOLUME`, `SOUND` |
| Requires | Control4 OS 3.1.3+ and a recent Control4 app |

<img src="docs/images/panel-sizes.png" alt="Panel at different screen sizes" width="720">

### Light driver: `hatch_rest.c4z`

| | |
|---|---|
| Device | A Light V2 color light |
| Main controls | Tap for power, slider for brightness, color wheel for color |
| Extras | **Sound** list and **Volume** slider (press and hold the light, then Extras) |
| Works with | Keypads (hold to ramp brightness), Lighting Scenes, "previous level" on |
| Requires | Control4 OS 3.3+ |

The two drivers can run side by side. For example, use the panel for everyday control, and keep a light driver hidden from Navigator for keypads and scenes.

### Shared power

The Gen 1 Hatch has a **single power switch** for both light and sound. Both drivers handle that consistently:

- **Off** turns everything off.
- **Light at 0%** keeps the sound playing.
- **Volume and sound changes** never turn the Hatch on or off.

## Bridge API (summary)

Routes are `/{target}/<action>`. `target` is a device name, a comma list such as `nursery,big-girl-room`, or `all`. **Every endpoint requires the token**, sent as `?token=…` or `Authorization: Bearer …`. The interactive API docs are off unless `HATCH_DOCS=true`. Volume and brightness are in percent.

```
GET  /health   GET /signal      GET  /{t}/status[?cached=true]
     /{t}/power/on|off|toggle        /{t}/sound/{name}
     /{t}/volume/{0-100}|up|down     /{t}/brightness/{0-100}
     /{t}/color/{hex}|gradient       /{t}/scene/{name}
     /{t}/identify              POST /{t}/state  {"power":true,"sound":"noise","volume":35,...}
```

Scenes live in `/etc/hatch-rest/config.yaml`, with optional per-device overrides. See [`bridge/README.md`](bridge/README.md).

## Development

Tests run on any machine, with no Pi, Bluetooth or Control4 hardware needed:

```bash
pip install -r bridge/requirements.txt httpx lupa pillow
python bridge/tests/test_api.py                   # bridge API with two simulated Hatch units
python bridge/tests/test_latency.py               # stay-connected speed, fail-fast, auto-reconnect, /signal
python bridge/tests/test_mgmt.py                  # kernel signal-strength request/reply encoding
python control4/light/tests/test_driver.py        # light driver Lua (Lua 5.1) against the real bridge
python control4/panel/tests/test_panel.py         # panel driver Lua: UIRequest bridge, HTTP API, programming
python control4/panel/tests/bridge_check.py       # panel page in headless Chrome via a simulated window.C4
python control4/panel/tests/fit_check.py          # panel fits without scrolling at 11 screen sizes
./control4/build.sh                               # rebuild control4/dist/*.c4z
```

The Chrome-based checks use `google-chrome` by default. Set `CHROME=/path/to/chrome` to use another binary. Screenshots go to `control4/panel/tests/out/`. Set `C4_OBJ_ARRAYS=1` to mimic Control4's JSON encoder writing lists as objects.

## Known limitations

- **Gen 1 Hatch only.** Wi-Fi Hatch models aren't supported.
- **Local-network bridge.** The Pi and the Control4 controller must reach each other.
- **Bluetooth.** The Hatch accepts one Bluetooth connection at a time, so the bridge can't reach a unit while the Hatch phone app is connected to it.
- **Not yet confirmed on hardware.**
  - The panel's WebView details (tile messages, the `controller://` URL and Navigator's JavaScript bridge) follow how other public drivers use them, not official Control4 documentation.
  - The light driver's Extras setup XML follows the documented Extras state format, but hasn't been verified against the official schema.
  - Set **Debug Mode** to On and check the Lua output if something doesn't behave.

## Credits

- The Bluetooth protocol was worked out by [Marcus-L/m4rcus.HatchBaby.Rest](https://github.com/Marcus-L/m4rcus.HatchBaby.Rest) and [kjoconnor/pyhatchbabyrest](https://github.com/kjoconnor/pyhatchbabyrest).
- Control4 interfaces follow the public [Snap One DriverWorks documentation](https://github.com/snap-one). WebView usage was informed by public community drivers; no third-party driver code is included.

## License

[MIT](LICENSE)
