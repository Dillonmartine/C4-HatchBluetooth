#!/usr/bin/env bash
# Build the Control4 drivers into control4/dist/*.c4z
# The panel driver MUST be named hatch_rest_panel.c4z (its tile icons are loaded by that name).
set -euo pipefail
cd "$(dirname "$0")"
mkdir -p dist
build() {  # build <src dir> <output name>
  rm -f "dist/$2"
  (cd "$1" && zip -qr -X "../dist/$2" driver.xml driver.lua www)
  echo "built dist/$2"
}
build panel hatch_rest_panel.c4z
build light hatch_rest.c4z
