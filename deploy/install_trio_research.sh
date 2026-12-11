#!/usr/bin/env bash
# install_trio_research.sh - the overnight research job.
# Run as root:  sudo bash /opt/trio/deploy/install_trio_research.sh
#
# Installs:
#   trio-research.service + .timer          Mon-Fri 16:05, sweep + verify
#   trio-research-digest.service + .timer   Mon-Fri 23:30, Telegram digest
#
# Both jobs are read-only: they walk the archive and write a leaderboard.  They
# cannot place, modify or cancel an order - the live path is untouched.
set -euo pipefail

[ "$(id -u)" -eq 0 ] || { echo "run as root: sudo bash $0"; exit 1; }
SRC=/opt/trio/deploy
say() { printf '\n== %s\n' "$*"; }

command -v /usr/bin/curl >/dev/null || { echo "curl missing (apt install curl)"; exit 1; }
command -v /usr/bin/sqlite3 >/dev/null || { echo "sqlite3 missing (apt install sqlite3)"; exit 1; }
[ -d /opt/trio/research ] || { echo "missing /opt/trio/research - upload the archive first"; exit 1; }
[ -x /opt/trio/bin/trio-research ] || {
  echo "missing /opt/trio/bin/trio-research"
  echo "run first: sudo bash /opt/trio/deploy/install_trio_tools.sh"
  exit 1
}
[ -x /opt/trio/.venv/bin/python ] || { echo "missing /opt/trio/.venv"; exit 1; }

say "window guard (/opt/trio/bin/trio-research-window)"
cat > /opt/trio/bin/trio-research-window <<'SCRIPT'
#!/usr/bin/env bash
# The research job may only start after the trading window has closed.
set -euo pipefail
export TZ=Asia/Kolkata
dow=$(date +%u)
hhmm=$(date +%H%M)
if [ "$dow" -gt 5 ]; then echo "weekend: the research job runs Mon-Fri only"; exit 1; fi
if [ "$hhmm" -lt 1600 ]; then
  echo "inside the trading window ($hhmm IST): refusing to start the sweep"
  exit 1
fi
echo "window ok ($(date '+%F %H:%M %Z'))"
SCRIPT
chmod 755 /opt/trio/bin/trio-research-window
chown root:root /opt/trio/bin/trio-research-window

say "digest notifier (/usr/local/bin/trio-research-notify)"
# It lives outside /opt/trio on purpose: that tree is mode 700 trio:trio, and
# this script has to be executable by the `agent` user, not just by trio.
cat > /usr/local/bin/trio-research-notify <<'SCRIPT'
#!/usr/bin/env bash
# Post the current research digest to Telegram.  Runs as the agent user so it
# can read the bot token, and asks the existing sudo grant for the digest.
set -euo pipefail
export TZ=Asia/Kolkata
F=/etc/trio-agent/agent.env
if [ ! -r "$F" ]; then echo "$F not readable - run as the agent user"; exit 0; fi
TOKEN=$(awk -F= '$1=="TRIO_AGENT_BOT_TOKEN"{print substr($0,index($0,"=")+1)}' "$F" | tr -d '"' | tr -d "'")
CHAT=$(awk -F= '$1=="TRIO_AGENT_CHAT_ID"{print substr($0,index($0,"=")+1)}' "$F" | tr -d '"' | tr -d "'")
if [ -z "$TOKEN" ] || [ -z "$CHAT" ]; then echo "no bot token/chat configured - nothing sent"; exit 0; fi
TEXT=$(sudo -n -u trio /opt/trio/bin/trio-research digest 2>&1 || true)
[ -n "$TEXT" ] || { echo "empty digest - nothing sent"; exit 0; }
# The body is multi-line, so it goes through a file: a curl config value cannot
# contain newlines, and a URL-encoded literal would hit the argv limit.
BODY=$(mktemp)
CFG=$(mktemp)
trap 'rm -f "$BODY" "$CFG"' EXIT
printf '%s' "$TEXT" > "$BODY"
chmod 600 "$BODY" "$CFG"
# Only the token is secret; keeping it in the config file keeps it out of `ps`.
printf 'url = "https://api.telegram.org/bot%s/sendMessage"\n' "$TOKEN" > "$CFG"
printf 'silent\nshow-error\nmax-time = 25\n' >> "$CFG"
curl --config "$CFG" \
  --data-urlencode "chat_id=$CHAT" \
  --data-urlencode "text@$BODY" >/dev/null \
  && echo "digest sent (${#TEXT} chars)"
SCRIPT
chmod 755 /usr/local/bin/trio-research-notify
chown root:root /usr/local/bin/trio-research-notify

say "capture (/opt/trio/bin/trio-archive)"
# The archive is the only source of REAL option premiums, and Kite cannot supply
# them after the fact.  So one run a day, after the close, is what grows the
# verification set.  Candles only: quotes are ~90% of the bytes and no backtest
# reads them.
cat > /opt/trio/bin/trio-archive <<'SCRIPT'
#!/usr/bin/env bash
# Capture today's NIFTY option premium candles, then rebuild the compact copy
# the research lab reads.  Read-only toward the broker: historical data and
# instrument dumps only.  Requires a live Kite token.
set -euo pipefail
export TZ=Asia/Kolkata PYTHONIOENCODING=utf-8
export SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt
export REQUESTS_CA_BUNDLE=/etc/ssl/certs/ca-certificates.crt
cd /opt/trio
PERIOD="${1:-5d}"
ARCHIVE=/opt/trio/research/options_archive.sqlite3
SLIM=/opt/trio/research/options_slim.sqlite3
LOG=/opt/trio/research/last_capture.log

free_gb=$(df -Pk /opt/trio | awk 'NR==2 {printf "%d", $4/1048576}')
if [ "$free_gb" -lt 3 ]; then
  echo "only ${free_gb} GB free on /opt/trio - skipping capture, keeping what we have" | tee -a "$LOG"
  exit 1
fi

echo "capture start $(date '+%F %T %Z') period=$PERIOD free=${free_gb}GB" | tee -a "$LOG"
BEFORE=$(sqlite3 "$ARCHIVE" 'SELECT COUNT(*) FROM candles' 2>/dev/null || echo 0)
if ! .venv/bin/python scripts/zerodha_options_archive.py \
      --underlyings NIFTY --period "$PERIOD" --no-quotes \
      --db "$ARCHIVE" >>"$LOG" 2>&1; then
  echo "capture FAILED - see $LOG (usually a stale Kite token: sudo trio-token)" | tee -a "$LOG"
  exit 1
fi
AFTER=$(sqlite3 "$ARCHIVE" 'SELECT COUNT(*) FROM candles' 2>/dev/null || echo 0)
# A dead token still exits 0: it writes the contract list and zero candles.
# Rebuilding the slim copy from that would throw away every real premium we
# already have, so refuse unless this run actually added rows.
if [ "$AFTER" -le "$BEFORE" ]; then
  echo "capture added 0 candles ($BEFORE -> $AFTER). Slim file left untouched." | tee -a "$LOG"
  echo "The Kite token is probably stale. Refresh it: sudo trio-token" | tee -a "$LOG"
  exit 1
fi

# Build the slim copy beside the old one, then rename: a running sweep keeps
# reading the file it already opened. Never replace a bigger file with a
# smaller one.
.venv/bin/python scripts/export_archive_slim.py \
    --src "$ARCHIVE" --out "$SLIM.tmp" >>"$LOG" 2>&1 \
  || { echo "slim export FAILED - see $LOG" | tee -a "$LOG"; rm -f "$SLIM.tmp"; exit 1; }
if [ -f "$SLIM" ] && [ "$(stat -c%s "$SLIM.tmp")" -lt "$(stat -c%s "$SLIM")" ]; then
  echo "new slim is smaller than the one in place - keeping the old one" | tee -a "$LOG"
  rm -f "$SLIM.tmp"
  exit 1
fi
mv -f "$SLIM.tmp" "$SLIM"
echo "capture done $(date '+%F %T %Z') candles $BEFORE -> $AFTER slim=$(du -h "$SLIM" | cut -f1)" | tee -a "$LOG"
SCRIPT
chmod 755 /opt/trio/bin/trio-archive
chown root:root /opt/trio/bin/trio-archive

say "systemd units"
for unit in trio-research.service trio-research.timer \
            trio-research-digest.service trio-research-digest.timer; do
  install -m 644 -o root -g root "$SRC/$unit" "/etc/systemd/system/$unit"
  echo "installed $unit"
done

systemctl daemon-reload
systemctl enable --now trio-research.timer
systemctl enable --now trio-research-digest.timer

say "result"
systemctl list-timers 'trio-research*' --no-pager || true
echo
echo "run one now (outside 09:00-16:00):  sudo trio-research sweep --symbol NIFTY --templates all --configs 150"
echo "send the digest now:                sudo -u agent /opt/trio/bin/trio-research-notify"
