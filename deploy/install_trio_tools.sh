#!/usr/bin/env bash
# install_trio_tools.sh - install the phone-friendly operator commands.
# Run as root:  sudo bash /opt/trio/deploy/install_trio_tools.sh
#
# Creates /opt/trio/bin/* (the real scripts, run as `trio`) and /usr/local/bin/*
# shims so the phone only needs short commands like:  sudo trio-token
set -euo pipefail

[ "$(id -u)" -eq 0 ] || { echo "run as root: sudo bash $0"; exit 1; }
ROOT=/opt/trio
mkdir -p "$ROOT/bin"

# Let the `trio` user read the systemd journal so `trio-logs` works from a phone.
if id trio >/dev/null 2>&1; then
  getent group systemd-journal >/dev/null 2>&1 && usermod -aG systemd-journal trio || true
  getent group adm >/dev/null 2>&1 && usermod -aG adm trio || true
fi

# ---------------------------------------------------------------- trio-token
cat > "$ROOT/bin/trio-token" <<'SCRIPT'
#!/usr/bin/env bash
# Refresh the daily Zerodha access token. Paste ONLY the request_token value.
set -euo pipefail
cd /opt/trio
KEY=$(grep -E '^ZERODHA_API_KEY=' .env | cut -d= -f2- | tr -d '"' | tr -d "'")
if [ -z "$KEY" ]; then echo "ZERODHA_API_KEY is empty in .env - fix that first."; exit 1; fi
cat <<EOF

1) Open this on your phone and log in (password + TOTP):
   https://kite.zerodha.com/connect/login?api_key=${KEY}&v=3

2) The page may fail to load - that is normal.
   Copy the WHOLE address bar, or just the request_token value:
   ...?request_token=XXXXXXXX&action=login&status=success

3) Paste it below and press Enter.

EOF
read -r -p "request_token (or full URL): " RT
RT=$(printf '%s' "$RT" | tr -d '[:space:]')
case "$RT" in
  *request_token=*) RT=$(printf '%s' "$RT" | sed -n 's/.*request_token=\([^&?]*\).*/\1/p') ;;
esac
RT=$(printf '%s' "$RT" | tr -cd 'A-Za-z0-9')
[ -n "$RT" ] || { echo "Nothing pasted - aborted."; exit 1; }
if [ "${#RT}" -lt 10 ]; then echo "That does not look like a token (len=${#RT}) - aborted."; exit 1; fi
echo "using token of length ${#RT}"
printf '%s\n' "$RT" | .venv/bin/python scripts/kite_token_refresh.py
# Belt and braces: the token file and its backup must never be group/world readable.
chmod 600 .env .env.bak 2>/dev/null || true
SCRIPT

# ---------------------------------------------------------------- trio-status
cat > "$ROOT/bin/trio-status" <<'SCRIPT'
#!/usr/bin/env bash
set -uo pipefail
cd /opt/trio
export TZ=Asia/Kolkata
export PYTHONIOENCODING=utf-8
export TRIO_MARKET_DATA_PROVIDER=zerodha
export TRADING_MODE=options_intraday
echo "local time : $(date '+%F %T %Z')"
echo "timer      : $(systemctl is-active trio-live.timer 2>/dev/null) / $(systemctl is-enabled trio-live.timer 2>/dev/null)"
systemctl list-timers trio-live.timer --no-pager 2>/dev/null | sed -n 2p
echo "egress IP  : $(curl -4 -s --max-time 10 https://api.ipify.org)"
echo "mode       : $(awk '/^ExecStart=/ && /--live/ {f=1} END {print (f ? "LIVE ORDERS ENABLED" : "preflight-only (safe)")}' /etc/systemd/system/trio-live.service)"
echo "env keys   : $(awk -F= '/^ZERODHA_API_KEY=/{print (length($2)>0?"set":"EMPTY")}' .env 2>/dev/null)"
echo
echo "--- preflight ---"
.venv/bin/python -u scripts/weekday_live.py --preflight \
  --weekday-live "$(date +%F)" --underlyings NIFTY 2>&1 | tail -18
SCRIPT

# ---------------------------------------------------------------- trio-dryrun
cat > "$ROOT/bin/trio-dryrun" <<'SCRIPT'
#!/usr/bin/env bash
set -euo pipefail
cd /opt/trio
export TZ=Asia/Kolkata PYTHONIOENCODING=utf-8
exec bash deploy/start_live_daily.sh --dry-run --once
SCRIPT

# ---------------------------------------------------------------- trio-logs
cat > "$ROOT/bin/trio-logs" <<'SCRIPT'
#!/usr/bin/env bash
set -uo pipefail
cd /opt/trio
export TZ=Asia/Kolkata
N="${1:-80}"
LOG="output/session_$(date +%F)_server.log"
if [ -f "$LOG" ]; then
  echo "== $LOG (last $N lines) =="
  tail -n "$N" "$LOG"
fi
echo "== systemd journal, today =="
journalctl -u trio-live --since today --no-pager -n "$N" 2>/dev/null | tail -n "$N"
SCRIPT

# ---------------------------------------------------------------- trio-flatten
cat > "$ROOT/bin/trio-flatten" <<'SCRIPT'
#!/usr/bin/env bash
# EMERGENCY: square off whatever is open, right now.
set -euo pipefail
cd /opt/trio
export TZ=Asia/Kolkata PYTHONIOENCODING=utf-8
export TRIO_MARKET_DATA_PROVIDER=zerodha TRADING_MODE=options_intraday
echo "This will FLATTEN all open NIFTY option positions."
ok="${TRIO_CONFIRM:-}"
if [ -z "$ok" ]; then read -r -p "Type FLAT to continue: " ok; fi
[ "$ok" = "FLAT" ] || { echo "aborted"; exit 1; }
.venv/bin/python -u scripts/weekday_live.py --flatten \
  --weekday-live "$(date +%F)" --underlyings NIFTY --confirm WEEKDAY-LIVE
echo "--- verifying ---"
.venv/bin/python -u scripts/weekday_live.py --preflight \
  --weekday-live "$(date +%F)" --underlyings NIFTY 2>&1 | grep -Ei 'flat|position' || true
SCRIPT

# ---------------------------------------------------------------- trio-live-on
cat > "$ROOT/bin/trio-live-on" <<'SCRIPT'
#!/usr/bin/env bash
set -euo pipefail
UNIT=/etc/systemd/system/trio-live.service
echo "This ARMS real orders for the next 09:10 IST run."
ok="${TRIO_CONFIRM:-}"
if [ -z "$ok" ]; then read -r -p "Type LIVE to continue: " ok; fi
[ "$ok" = "LIVE" ] || { echo "aborted"; exit 1; }
sed -i 's|run_daily.py --underlyings|run_daily.py --live --underlyings|' "$UNIT"
systemctl daemon-reload
grep ExecStart "$UNIT"
echo "ARMED."
SCRIPT

# ---------------------------------------------------------------- trio-live-off
cat > "$ROOT/bin/trio-live-off" <<'SCRIPT'
#!/usr/bin/env bash
set -euo pipefail
UNIT=/etc/systemd/system/trio-live.service
sed -i 's|run_daily.py --live --underlyings|run_daily.py --underlyings|' "$UNIT"
systemctl daemon-reload
grep ExecStart "$UNIT"
echo "DISARMED (preflight-only)."
SCRIPT

# ---------------------------------------------------------------- trio-lockdown
cat > "$ROOT/bin/trio-lockdown" <<'SCRIPT'
#!/usr/bin/env bash
# Disable password logins. Only run this AFTER your phone can log in with the key.
set -euo pipefail
F=/etc/ssh/sshd_config.d/99-trio-keyonly.conf
echo "This disables SSH password login for everyone."
ok="${TRIO_CONFIRM:-}"
if [ -z "$ok" ]; then read -r -p "Type KEYONLY to continue: " ok; fi
[ "$ok" = "KEYONLY" ] || { echo "aborted"; exit 1; }
printf 'PasswordAuthentication no\nKbdInteractiveAuthentication no\nPubkeyAuthentication yes\n' > "$F"
sshd -t
systemctl reload ssh 2>/dev/null || systemctl reload sshd
echo "Password login disabled. Key login still works - test it NOW in a second session."
SCRIPT

# ---------------------------------------------------------------- trio-probe
cat > "$ROOT/bin/trio-probe" <<'SCRIPT'
#!/usr/bin/env bash
# Prove that THIS server's IP may place orders, using one deep-out-of-the-money
# 1-lot LIMIT that is cancelled a second later. Nothing can realistically fill.
set -euo pipefail
cd /opt/trio
export TZ=Asia/Kolkata
export PYTHONIOENCODING=utf-8
export TRIO_MARKET_DATA_PROVIDER=zerodha
export TRADING_MODE=options_intraday
echo "Sends ONE real 1-lot LIMIT order far below market, then cancels it."
echo "If Kite rejects it with 'IP ... is not allowed', whitelist this IP:"
echo "  $(curl -4 -s --max-time 10 https://api.ipify.org)"
echo
exec .venv/bin/python -u scripts/weekday_live.py --probe-order --underlyings NIFTY
SCRIPT

# ---------------------------------------------------------------- trio-timer
cat > "$ROOT/bin/trio-timer" <<'SCRIPT'
#!/usr/bin/env bash
# Enable or disable the weekday 09:10 IST timer.
set -euo pipefail
state="${1:-}"
case "$state" in
  on)
    systemctl enable --now trio-live.timer
    ;;
  off)
    systemctl disable --now trio-live.timer
    ;;
  *)
    echo "usage: trio-timer on|off"; exit 2
    ;;
esac
echo "timer: $(systemctl is-enabled trio-live.timer 2>&1) / $(systemctl is-active trio-live.timer 2>&1)"
systemctl list-timers trio-live.timer --no-pager 2>/dev/null | sed -n 2p
SCRIPT

# ---------------------------------------------------------------- trio-read
cat > "$ROOT/bin/trio-read" <<'SCRIPT'
#!/usr/bin/env bash
# Whitelisted read-only file dump. The allow-list lives here, not in sudoers,
# so a typo can never turn into "cat anything".
set -uo pipefail
cd /opt/trio
newest() { ls -t "$@" 2>/dev/null | head -1; }
case "${1:-}" in
  config)
    sed -n '1,300p' config/options_intraday.yaml ;;
  market)
    sed -n '1,200p' config/market.yaml ;;
  state)
    if [ -f runtime/live_state.json ]; then sed -n '1,200p' runtime/live_state.json
    else echo "no runtime/live_state.json - no session has run since the last deploy"; fi ;;
  plan)
    f=$(newest output/*plan*.json output/*intraday*.json)
    [ -n "$f" ] && { echo "== $f =="; sed -n '1,200p' "$f"; } || echo "no plan file yet" ;;
  scan)
    f=$(newest output/chain_diagnostics/*latest.json output/chain_diagnostics/*.json)
    [ -n "$f" ] && { echo "== $f =="; sed -n '1,150p' "$f"; } || echo "no scan diagnostics yet" ;;
  positions)
    f=$(newest runtime/live_state.json output/*positions*.json)
    if [ -n "$f" ]; then echo "== $f =="; grep -Ei 'position|qty|entry|premium|pnl' "$f" | head -40
    else echo "no position file - nothing open, or no session has run"; fi ;;
  *)
    echo "usage: trio-read config|market|state|plan|scan|positions"; exit 2 ;;
esac
SCRIPT

# ---------------------------------------------------------------- trio-research
cat > "$ROOT/bin/trio-research" <<'SCRIPT'
#!/usr/bin/env bash
# Research lab.  It cannot place an order: every subcommand only reads the
# archive and writes leaderboard files under /opt/trio/research.
set -euo pipefail
cd /opt/trio
export TZ=Asia/Kolkata PYTHONIOENCODING=utf-8
export TRIO_RESEARCH_HOME=/opt/trio/research
# The conda python does not pick up the system trust store on its own; without
# this the Kite history pull dies with CERTIFICATE_VERIFY_FAILED.
export SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt
export REQUESTS_CA_BUNDLE=/etc/ssl/certs/ca-certificates.crt
cmd="${1:-status}"
[ $# -gt 0 ] && shift
case "$cmd" in
  capture) exec /opt/trio/bin/trio-archive "${1:-5d}" ;;
  status|sync|digest|report|verify|sweep|download) ;;
  *) echo "usage: trio-research status|sync|digest|report|verify|sweep|download|capture"; exit 2 ;;
esac
exec .venv/bin/python -m research_lab "$cmd" "$@"
SCRIPT

# ---------------------------------------------------------------- trio-help
cat > "$ROOT/bin/trio-help" <<'SCRIPT'
#!/usr/bin/env bash
cat <<'EOF'
TRIO operator commands (all usable from a phone over SSH)
----------------------------------------------------------------
sudo trio-token      refresh today's Kite token  (do this before 09:00)
sudo trio-status     time, timer, egress IP, mode, preflight result
sudo trio-dryrun     full scan, places NO orders
sudo trio-probe      prove orders work from this IP (1 lot, cancelled)
sudo trio-logs [n]   today's session log (or systemd journal)
sudo trio-read X     config | market | state | plan | scan | positions
sudo trio-timer on   enable the 09:10 weekday timer (or: off)
sudo trio-live-on    arm real orders      (asks you to type LIVE)
sudo trio-live-off   disarm -> preflight only
sudo trio-flatten    EMERGENCY square-off (asks you to type FLAT)
sudo trio-lockdown   disable SSH password login (key only)
sudo trio-research status   data coverage + last overnight leaderboard
sudo trio-research capture  save today's real option premiums (needs trio-token)
sudo trio-research digest   the research digest (safe, read-only)
sudo trio-research sweep    run a parameter sweep (CPU heavy, nightly)
sudo trio-research download pull index history from Kite (needs today's token)
sudo trio-help       this list
----------------------------------------------------------------
Files: /opt/trio/.env (secrets)   Logs: /opt/trio/output/
Research: /opt/trio/research/  (leaderboard.md)
EOF
SCRIPT

chmod 755 "$ROOT"/bin/trio-*
chown root:root "$ROOT"/bin/trio-*

# ---------------------------------------------------------------- shims
for c in token status dryrun probe logs read help research; do
  cat > "/usr/local/bin/trio-$c" <<EOF
#!/usr/bin/env bash
exec sudo -u trio -H env HOME=/opt/trio $ROOT/bin/trio-$c "\$@"
EOF
  chmod 755 "/usr/local/bin/trio-$c"
done

# these change service state or touch the broker, so they run as root
for c in live-on live-off flatten lockdown timer; do
  cat > "/usr/local/bin/trio-$c" <<EOF
#!/usr/bin/env bash
exec $ROOT/bin/trio-$c "\$@"
EOF
  chmod 755 "/usr/local/bin/trio-$c"
done

echo "Installed:"
ls -1 /usr/local/bin/trio-*
