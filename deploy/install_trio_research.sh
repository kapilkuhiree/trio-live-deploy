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
