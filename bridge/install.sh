#!/usr/bin/env bash
# Install the Hatch Rest bridge on Raspberry Pi OS (Bookworm or later).
# Usage:  sudo ./install.sh
set -euo pipefail

if [[ $EUID -ne 0 ]]; then echo "Run with sudo"; exit 1; fi

APP=/opt/hatch-rest
ETC=/etc/hatch-rest
SRC="$(cd "$(dirname "$0")" && pwd)"

echo "==> System packages"
apt-get update -qq
apt-get install -y -qq bluetooth bluez python3-venv python3-pip rfkill

echo "==> Make sure Bluetooth is up"
# pi-bluetooth attaches the Pi's onboard UART radio (hciuart/btuart); harmless elsewhere
if apt-cache show pi-bluetooth &>/dev/null; then apt-get install -y -qq pi-bluetooth; fi
rfkill unblock bluetooth || true
systemctl enable bluetooth
systemctl restart hciuart 2>/dev/null || true
systemctl restart bluetooth

bt_ok() {
  systemctl is-active --quiet bluetooth && timeout 10 bluetoothctl list 2>/dev/null | grep -q '^Controller'
}
for i in {1..10}; do bt_ok && break; sleep 1; done
if ! bt_ok; then
  echo
  echo "!! Bluetooth is not working on this Pi, so nothing can talk to the Hatch yet."
  echo "   service: $(systemctl is-active bluetooth)"
  echo "   adapters: $(timeout 10 bluetoothctl list 2>/dev/null || echo none)"
  echo "   --- rfkill ---";            rfkill list 2>/dev/null || true
  echo "   --- bluetooth log ---";     journalctl -u bluetooth -b --no-pager 2>/dev/null | tail -15
  echo "   --- kernel ---";            dmesg 2>/dev/null | grep -iE 'bluetooth|hci|btuart' | tail -10
  echo "   --- boot config ---";       grep -nE 'disable-bt|miniuart-bt|^dtoverlay' /boot/firmware/config.txt /boot/config.txt 2>/dev/null || true
  echo
  echo "   Fix that (see README > Troubleshooting), then re-run: sudo ./install.sh"
  exit 1
fi
echo "    Bluetooth OK: $(bluetoothctl list | head -1)"

echo "==> Service user"
id hatch &>/dev/null || useradd --system --no-create-home --shell /usr/sbin/nologin hatch
usermod -aG bluetooth hatch

echo "==> App files"
mkdir -p "$APP"
cp -r "$SRC/hatch_rest" "$SRC/requirements.txt" "$APP/"
python3 -m venv "$APP/venv"
"$APP/venv/bin/pip" install -q --upgrade pip
"$APP/venv/bin/pip" install -q -r "$APP/requirements.txt"
chown -R root:root "$APP"

echo "==> Config"
mkdir -p "$ETC"
if [[ ! -f "$ETC/hatch-rest.env" ]]; then
  cp "$SRC/hatch-rest.env.example" "$ETC/hatch-rest.env"
  TOKEN=$(python3 -c 'import secrets;print(secrets.token_urlsafe(24))')
  sed -i "s|^HATCH_TOKEN=.*|HATCH_TOKEN=$TOKEN|" "$ETC/hatch-rest.env"
  echo "    Generated API token: $TOKEN"
fi
chown -R root:hatch "$ETC"
chmod 750 "$ETC"; chmod 640 "$ETC"/*

echo "==> Scanning for Hatch Rest units (close the Hatch app on every phone first)"
if [[ ! -f "$ETC/config.yaml" ]]; then
  TMP=$(mktemp -d)
  "$APP/venv/bin/python" -m hatch_rest.scan --add "$TMP/devices.yaml" || true
  if [[ -s "$TMP/devices.yaml" ]]; then
    {
      sed -n '1,/^devices:/p' "$SRC/config.example.yaml" | sed '$d'
      cat "$TMP/devices.yaml"
      echo
      sed -n '/^# Global scenes/,$p' "$SRC/config.example.yaml"
    } > "$ETC/config.yaml"
    echo "    Wrote $ETC/config.yaml. Rename hatch1/hatch2 to something meaningful."
  else
    cp "$SRC/config.example.yaml" "$ETC/config.yaml"
    echo "    !! No units found. Edit the example addresses in $ETC/config.yaml"
  fi
  rm -rf "$TMP"
else
  "$APP/venv/bin/python" -m hatch_rest.scan || true
  echo "    Existing $ETC/config.yaml kept. Add any new addresses above by hand."
fi
chown root:hatch "$ETC/config.yaml"; chmod 640 "$ETC/config.yaml"

echo "==> systemd"
cp "$SRC/hatch-rest.service" /etc/systemd/system/hatch-rest.service
systemctl daemon-reload
systemctl enable hatch-rest
systemctl restart hatch-rest   # restart so an update takes effect (enable --now won't restart a running service)
sleep 2
systemctl --no-pager --lines=5 status hatch-rest || true

IP=$(hostname -I | awk '{print $1}')
PORT=$(grep -E '^HATCH_PORT=' "$ETC/hatch-rest.env" | cut -d= -f2)
echo
echo "Done.  Try:  curl \"http://$IP:${PORT:-8080}/all/status?token=\$(sudo grep -oP '(?<=HATCH_TOKEN=).*' $ETC/hatch-rest.env)\""
echo "Docs:       http://$IP:${PORT:-8080}/docs"
