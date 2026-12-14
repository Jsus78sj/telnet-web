#!/usr/bin/env bash
# Copies the web app's sources into the Android project before building.
# Run from anywhere:  bash android/sync.sh
set -e
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PY="$ROOT/android/app/src/main/python"
WEB="$ROOT/android/app/src/main/assets/web"

rm -rf "$WEB"
mkdir -p "$PY" "$WEB"
cp "$ROOT/app.py" "$ROOT/telnet_engine.py" "$PY/"
cp -r "$ROOT/templates" "$ROOT/static" "$WEB/"
echo "[sync] python -> $PY"
echo "[sync] assets -> $WEB"
