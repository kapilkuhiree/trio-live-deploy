#!/usr/bin/env bash
# bootstrap_lightsail.sh - one-shot server setup for a FRESH Ubuntu 22.04/24.04 box
#                          (AWS Lightsail Mumbai, or any normal VPS with working apt).
#
# Expects the TRIO bundle to already be at /opt/trio (uploaded via scp/tar).
# Run as root:  sudo bash /opt/trio/deploy/bootstrap_lightsail.sh
#
# What it does:
#   1. sets timezone Asia/Kolkata
#   2. installs Python 3.11 (apt/deadsnakes; falls back to conda-forge if apt is blocked)
#   3. builds /opt/trio/.venv from the hashed requirements-server.lock
#   4. fixes ZoneInfo (tzdata) and permissions for the `trio` service user
#   5. installs the systemd service + timer (PREFLIGHT-ONLY by default)
#
# Safe to re-run: steps are idempotent.
set -euo pipefail

ROOT="/opt/trio"
PY_PREFIX="/opt/python311"
export DEBIAN_FRONTEND=noninteractive

log() { printf '\n== %s ==\n' "$*"; }
die() { printf '\nFAILED: %s\n' "$*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die "run as root: sudo bash $ROOT/deploy/bootstrap_lightsail.sh"
[ -f "$ROOT/requirements-server.lock" ] || die "bundle missing at $ROOT (requirements-server.lock not found)"

log "1/6 timezone + base packages"
timedatectl set-timezone Asia/Kolkata 2>/dev/null || ln -sf /usr/share/zoneinfo/Asia/Kolkata /etc/localtime
apt-get update -qq || echo "WARN: apt-get update failed (continuing)"
apt-get install -y -qq ca-certificates curl rsync tzdata python3 python3-venv python3-pip \
  || echo "WARN: some base packages failed (continuing)"

log "2/6 Python 3.11"
PY=""
if [ -x "$PY_PREFIX/bin/python3.11" ]; then
  PY="$PY_PREFIX/bin/python3.11"
  echo "reusing existing $PY"
else
  # Preferred: distro packages (fast, works on Lightsail/DO/Vultr).
  if ! command -v python3.11 >/dev/null 2>&1; then
    apt-get install -y -qq software-properties-common || true
    add-apt-repository -y ppa:deadsnakes/ppa >/dev/null 2>&1 || true
    apt-get update -qq || true
    apt-get install -y -qq python3.11 python3.11-venv python3.11-dev || true
  fi
  if command -v python3.11 >/dev/null 2>&1; then
    PY="$(command -v python3.11)"
    echo "using distro $PY"
  else
    # Fallback: self-contained conda-forge build (needs only pypi/conda, never apt).
    echo "python3.11 not available from apt -> conda-forge fallback"
    TRIO_PY_PREFIX="$PY_PREFIX" python3 "$ROOT/deploy/install_python311_conda.py"
    PY="$PY_PREFIX/bin/python3.11"
  fi
fi
"$PY" -V || die "python 3.11 not runnable"
# The interpreter must not be writable by the service user, and must not sit inside
# the repo (pytest would collect stdlib test packages).
chmod -R go+rX "$PY_PREFIX" 2>/dev/null || true

log "3/6 venv + hashed lock"
cd "$ROOT"
if [ ! -x .venv/bin/python ]; then
  "$PY" -m venv .venv
fi
.venv/bin/python -m pip install --quiet --upgrade pip setuptools wheel
echo "installing requirements-server.lock (--require-hashes)"
.venv/bin/python -m pip install --quiet --require-hashes -r requirements-server.lock \
  || die "hashed lock install failed"

log "4/6 tzdata + runtime dirs"
if ! .venv/bin/python -c "import zoneinfo; zoneinfo.ZoneInfo('Asia/Kolkata')" 2>/dev/null; then
  .venv/bin/python -m pip install --quiet tzdata tzdata
  .venv/bin/python -c "import zoneinfo; zoneinfo.ZoneInfo('Asia/Kolkata'); print('zoneinfo OK')"
fi
mkdir -p output runtime logs

log "5/6 service user + permissions"
id -u trio >/dev/null 2>&1 || useradd --system --create-home --home-dir /opt/trio --shell /usr/sbin/nologin trio
chown -R trio:trio "$ROOT"
chmod 750 "$ROOT"
[ -f "$ROOT/.env" ] && chmod 600 "$ROOT/.env"

log "6/6 systemd units (preflight-only until you add --live)"
bash "$ROOT/deploy/install_systemd.sh"

echo
echo "=============================================================="
echo " BOOTSTRAP DONE"
echo "=============================================================="
echo " python : $($ROOT/.venv/bin/python -V 2>&1)"
echo " pandas : $($ROOT/.venv/bin/python -c 'import pandas;print(pandas.__version__)' 2>&1)"
echo " numpy  : $($ROOT/.venv/bin/python -c 'import numpy;print(numpy.__version__)' 2>&1)"
echo " egress : $(curl -4 -s --max-time 10 https://api.ipify.org)"
echo
echo " Next:"
echo "   1) put real secrets in $ROOT/.env (chmod 600, owned by trio)"
echo "   2) whitelist the egress IP above in Kite -> Allowed IPs (ONCE, it is static)"
echo "   3) sudo -u trio bash -lc 'cd $ROOT && .venv/bin/python scripts/kite_token_refresh.py'"
echo "   4) sudo -u trio bash -lc 'cd $ROOT && bash deploy/start_live_daily.sh --dry-run --once'"
echo "   5) only after a clean dry-run: add --live to /etc/systemd/system/trio-live.service"
echo "=============================================================="
