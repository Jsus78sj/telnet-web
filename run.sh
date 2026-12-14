#!/usr/bin/env bash
# TELNET Web launcher
set -e
cd "$(dirname "$0")"
PY=${PYTHON:-python3}
if [ ! -d .venv ]; then
  echo "[*] creating virtualenv ..."
  $PY -m venv .venv
fi
. .venv/bin/activate
pip install -q -r requirements.txt
PORT=${PORT:-8000}
echo "[*] http://127.0.0.1:$PORT"
exec python app.py
