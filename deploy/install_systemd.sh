#!/usr/bin/env bash
# install_systemd.sh - install the service + timer on Ubuntu
# Run: sudo bash deploy/install_systemd.sh
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

if [ "$(id -u)" -ne 0 ]; then
  echo "run as root: sudo bash deploy/install_systemd.sh"; exit 1; fi

id -u trio >/dev/null 2>&1 || useradd --system --create-home --home-dir /opt/trio --shell /usr/sbin/nologin trio || true
mkdir -p /opt/trio
# Copy only if installing from a different location.
if [ "$ROOT" != "/opt/trio" ]; then
  echo "Copying $ROOT -> /opt/trio (preserving .env if present)"
  rsync -a --exclude '.venv' --exclude '__pycache__' --exclude '.git' "$ROOT/" /opt/trio/
fi

chown -R trio:trio /opt/trio
chmod 700 /opt/trio
[ -f /opt/trio/.env ] && chmod 600 /opt/trio/.env

# Non-secret env overrides live here.
if [ ! -f /etc/trio-live.env ]; then
  cat > /etc/trio-live.env <<'ENV'
# Optional: dead-man's-switch ping URL (healthchecks.io). Leave empty to disable.
# HEALTHCHECK_URL=https://hc-ping.com/your-uuid
HEALTHCHECK_URL=
ENV
  chmod 600 /etc/trio-live.env
fi

cp /opt/trio/deploy/trio-live.service /etc/systemd/system/trio-live.service
cp /opt/trio/deploy/trio-live.timer   /etc/systemd/system/trio-live.timer

# FAIL-SAFE: the shipped unit carries --live. Installing it unattended must never arm
# real orders on a brand-new host, so strip --live unless explicitly requested.
if [ "${TRIO_ENABLE_LIVE:-0}" = "1" ]; then
  echo "TRIO_ENABLE_LIVE=1 -> installing with REAL ORDERS enabled"
else
  sed -i 's|run_daily.py --live |run_daily.py |' /etc/systemd/system/trio-live.service
  echo "Installed PREFLIGHT-ONLY (no --live). Arm real orders with:"
  echo "  sudo sed -i 's|run_daily.py --underlyings|run_daily.py --live --underlyings|' /etc/systemd/system/trio-live.service && sudo systemctl daemon-reload"
fi

systemctl daemon-reload
systemctl enable trio-live.timer
systemctl start trio-live.timer

echo
systemctl status trio-live.timer --no-pager || true
echo
echo "Installed. IMPORTANT next steps:"
echo "  - put real .env at /opt/trio/.env (chmod 600)"
echo "  - refresh token each morning: sudo -u trio bash -lc 'cd /opt/trio && .venv/bin/python scripts/kite_token_refresh.py'"
echo "  - test: sudo -u trio bash -lc 'cd /opt/trio && bash deploy/start_live_daily.sh --dry-run --once'"
echo "  - the timer starts the service at 09:10 IST Mon-Fri; run_daily.py skips holidays."
echo "  - this install is PRE-FLIGHT ONLY by design. To arm real orders after a clean"
echo "    dry run, add --live to /etc/systemd/system/trio-live.service and daemon-reload."