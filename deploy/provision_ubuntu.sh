#!/usr/bin/env bash
# provision_ubuntu.sh - one-time server setup (Ubuntu 22.04/24.04, Mumbai VPS)
# Run as a user that can sudo. Installs Python 3.11, creates venv, installs deps.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

echo "== TRIO provision =="
echo "root=$ROOT"

sudo apt-get update
sudo apt-get install -y software-properties-common curl git tzdata
# Python 3.11 (matches .python-version and requirements-server.lock)
if ! command -v python3.11 >/dev/null 2>&1; then
  sudo add-apt-repository -y ppa:deadsnakes/ppa || true
  sudo apt-get update
  sudo apt-get install -y python3.11 python3.11-venv python3.11-dev
fi

PY=python3.11
"$PY" -m venv .venv
. .venv/bin/activate
python -m pip install --upgrade pip

if [ -f requirements-server.lock ]; then
  echo "Installing hashed server lock (preferred)..."
  python -m pip install --require-hashes -r requirements-server.lock
else
  echo "Lock missing; installing requirements-server.txt (less strict)."
  python -m pip install -r requirements-server.txt
fi

mkdir -p output runtime logs
cp -n .env.example .env || true

echo
echo "== DONE =="
echo "Next:"
echo "  1) edit $ROOT/.env  (ZERODHA_API_KEY/SECRET/ACCESS_TOKEN, TELEGRAM_*)"
echo "  2) whitelist this server's public IPv4 in Kite developer console:"
echo "       curl -4 https://api.ipify.org; echo"
echo "  3) refresh token:  cd $ROOT && .venv/bin/python scripts/kite_token_refresh.py"
echo "  4) dry run:        cd $ROOT && bash deploy/start_live_daily.sh --dry-run --once"
echo "  5) install timer:  sudo bash deploy/install_systemd.sh"