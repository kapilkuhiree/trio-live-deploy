#!/usr/bin/env bash
# install_trio_agent.sh - install the Telegram operator agent (trio-agent).
#
# Run as root AFTER install_trio_tools.sh:
#   sudo bash /opt/trio/deploy/install_trio_agent.sh
#
# Optional environment:
#   TRIO_AGENT_BOT_TOKEN=123:abc   dedicated bot (recommended)
#   TRIO_AGENT_GEMINI_KEY=...      free LLM key; chat is optional, commands work without it
#   TRIO_AGENT_NO_START=1          install but do not start the service
#
# Idempotent: re-running updates the code and the sudo policy but never
# overwrites /etc/trio-agent/agent.env (so keys survive an upgrade).
set -euo pipefail

[ "$(id -u)" -eq 0 ] || { echo "run as root: sudo bash $0"; exit 1; }

SRC=/opt/trio/agents
DEST=/opt/trio-agent
CONF=/etc/trio-agent
UNIT_SRC=/opt/trio/deploy/trio-agent.service
AGENT=agent

say() { printf '\n== %s\n' "$*"; }

# ------------------------------------------------------------ preconditions
say "preconditions"
[ -d "$SRC/trio_agent" ] || { echo "missing $SRC/trio_agent - upload the bundle first"; exit 1; }
for f in /opt/trio/bin/trio-status /opt/trio/bin/trio-read /opt/trio/bin/trio-timer; do
  [ -x "$f" ] || { echo "missing $f"
    echo "run this first:  sudo bash /opt/trio/deploy/install_trio_tools.sh"
    exit 1; }
done
command -v /usr/bin/python3 >/dev/null || { echo "python3 missing"; exit 1; }
[ -f "$UNIT_SRC" ] || { echo "missing $UNIT_SRC"; exit 1; }
echo "ok"

# ------------------------------------------------------------------ the user
say "user: $AGENT"
if id "$AGENT" >/dev/null 2>&1; then
  echo "already exists"
else
  useradd --system --home-dir "$DEST" --shell /usr/sbin/nologin --user-group "$AGENT"
  echo "created"
fi

# ------------------------------------------------------------------ the code
say "code  (/opt/trio-agent, root-owned so the agent cannot edit itself)"
install -d -m 755 -o root -g root "$DEST"
install -d -m 755 -o root -g root "$DEST/trio_agent"
install -m 644 -o root -g root "$SRC"/trio_agent/*.py "$DEST/trio_agent/"
install -m 644 -o root -g root "$SRC/providers.json" "$DEST/providers.json"
[ -f "$SRC/README.md" ] && install -m 644 -o root -g root "$SRC/README.md" "$DEST/README.md"
install -d -m 700 -o "$AGENT" -g "$AGENT" "$DEST/data"
echo "installed $(ls -1 "$DEST"/trio_agent/*.py | wc -l) modules"

# ------------------------------------------------------------------- secrets
say "secrets (/etc/trio-agent, mode 640 root:$AGENT)"
install -d -m 750 -o root -g "$AGENT" "$CONF"
if [ -f "$CONF/agent.env" ]; then
  echo "agent.env exists - kept as is (delete it to regenerate)"
else
  TOKEN="${TRIO_AGENT_BOT_TOKEN:-}"
  SHARED=0
  if [ -z "$TOKEN" ]; then
    # Fall back to the alerts bot.  It polls getUpdates for /start joins, so a
    # dedicated bot is better; this keeps the install working either way.
    TOKEN=$(awk -F= '/^TELEGRAM_BOT_TOKEN=/{print substr($0, index($0,"=")+1)}' /opt/trio/.env 2>/dev/null | tr -d '"' | tr -d "'")
    SHARED=1
  fi
  CHAT=$(awk -F= '/^TELEGRAM_CHAT_ID=/{print substr($0, index($0,"=")+1)}' /opt/trio/.env 2>/dev/null | tr -d '"' | tr -d "'")
  umask 077
  {
    echo "# TRIO ops agent - keep this file at 640 root:$AGENT"
    echo "# Telegram"
    echo "TRIO_AGENT_BOT_TOKEN=$TOKEN"
    echo "TRIO_AGENT_CHAT_ID=${CHAT}"
    echo "TRIO_AGENT_SHARED_TOKEN=$SHARED"
    echo ""
    echo "# Optional: free LLM providers. Leave blank for commands-only mode."
    echo "GEMINI_API_KEY=${TRIO_AGENT_GEMINI_KEY:-}"
    echo "GROQ_API_KEY="
    echo "OPENROUTER_API_KEY="
  } > "$CONF/agent.env"
  umask 022
  echo "written (bot token ${#TOKEN} chars, shared_with_alerts=$SHARED)"
fi

# Every provider the chain knows about gets a line, so enabling one is an edit
# rather than a documentation hunt.
for kv in NVIDIA_API_KEY= GROQ_API_KEY= GEMINI_API_KEY= SAMBANOVA_API_KEY= \
          CEREBRAS_API_KEY= OPENCODE_ZEN_API_KEY= OPENROUTER_API_KEY= \
          POLLINATIONS_API_KEY= TAVILY_API_KEY= SERPER_API_KEY=; do
  key=${kv%%=*}
  grep -qE "^[[:space:]]*${key}=" "$CONF/agent.env" || printf '%s\n' "$kv" >> "$CONF/agent.env"
done
chown root:"$AGENT" "$CONF/agent.env"
chmod 640 "$CONF/agent.env"

# ---------------------------------------------------------- trio-agent-key
say "key helper (/usr/local/bin/trio-agent-key)"
cat > /usr/local/bin/trio-agent-key <<'KEYSCRIPT'
#!/usr/bin/env bash
# Store one API key without opening an editor.
#   sudo trio-agent-key nvidia      paste when prompted
#   sudo trio-agent-key list        which keys are set (never prints values)
#   sudo trio-agent-key nvidia --clear
set -uo pipefail
F=/etc/trio-agent/agent.env
[ "$(id -u)" -eq 0 ] || { echo "run as root: sudo trio-agent-key ${1:-nvidia}"; exit 1; }
[ -f "$F" ] || { echo "$F is missing - run install_trio_agent.sh first"; exit 1; }

name="$(printf '%s' "${1:-}" | tr '[:upper:]' '[:lower:]')"
mode="${2:-}"
case "$name" in
  nvidia)       var=NVIDIA_API_KEY ;;
  gemini|google) var=GEMINI_API_KEY ;;
  groq)         var=GROQ_API_KEY ;;
  sambanova)    var=SAMBANOVA_API_KEY ;;
  cerebras)     var=CEREBRAS_API_KEY ;;
  openrouter)   var=OPENROUTER_API_KEY ;;
  opencode|zen) var=OPENCODE_ZEN_API_KEY ;;
  pollinations) var=POLLINATIONS_API_KEY ;;
  tavily)       var=TAVILY_API_KEY ;;
  serper)       var=SERPER_API_KEY ;;
  bot)          var=TRIO_AGENT_BOT_TOKEN ;;
  chat)         var=TRIO_AGENT_CHAT_ID ;;
  list|"")
    echo "provider  variable                 state"
    for pair in nvidia:NVIDIA_API_KEY gemini:GEMINI_API_KEY groq:GROQ_API_KEY \
                sambanova:SAMBANOVA_API_KEY cerebras:CEREBRAS_API_KEY \
                openrouter:OPENROUTER_API_KEY opencode:OPENCODE_ZEN_API_KEY \
                pollinations:POLLINATIONS_API_KEY tavily:TAVILY_API_KEY \
                serper:SERPER_API_KEY bot:TRIO_AGENT_BOT_TOKEN \
                chat:TRIO_AGENT_CHAT_ID; do
      p=${pair%%:*}; v=${pair##*:}
      val=$(awk -F= -v k="$v" '$1==k {print substr($0, index($0,"=")+1)}' "$F")
      if [ -n "$val" ]; then printf '%-10s %-22s set (%d chars)\n' "$p" "$v" "${#val}"
      else printf '%-10s %-22s empty\n' "$p" "$v"; fi
    done
    exit 0 ;;
  *)
    echo "unknown provider '$name'"; echo "use: nvidia gemini groq sambanova cerebras openrouter opencode pollinations tavily serper bot chat list"
    exit 2 ;;
esac

if [ "$mode" = "--clear" ]; then
  KEYVAL="" /usr/bin/python3 - "$F" "$var" <<'PY'
import os, pathlib, sys
path, key = sys.argv[1], sys.argv[2]
p = pathlib.Path(path)
out, seen = [], False
for line in p.read_text().splitlines():
    if line.strip().startswith(key + "="):
        out.append(f"{key}="); seen = True
    else:
        out.append(line)
if not seen:
    out.append(f"{key}=")
p.write_text("\n".join(out) + "\n")
PY
  echo "$var cleared"
else
  printf 'Paste the %s key (input is hidden), then Enter: ' "$name" >&2
  IFS= read -rs key || { echo; echo "nothing pasted"; exit 1; }
  echo >&2
  key=$(printf '%s' "$key" | tr -d '[:space:]')
  [ -n "$key" ] || { echo "empty - nothing changed"; exit 1; }
  if [ "${#key}" -lt 10 ]; then echo "that is only ${#key} chars - refusing (paste again)"; exit 1; fi
  KEYVAL="$key" /usr/bin/python3 - "$F" "$var" <<'PY'
import os, pathlib, sys
path, key = sys.argv[1], sys.argv[2]
val = os.environ["KEYVAL"]
p = pathlib.Path(path)
out, seen = [], False
for line in p.read_text().splitlines():
    if line.strip().startswith(key + "="):
        out.append(f"{key}={val}"); seen = True
    else:
        out.append(line)
if not seen:
    out.append(f"{key}={val}")
p.write_text("\n".join(out) + "\n")
PY
  if [ "$var" = "TRIO_AGENT_BOT_TOKEN" ]; then
    KEYVAL="0" /usr/bin/python3 - "$F" "TRIO_AGENT_SHARED_TOKEN" <<'PY'
import os, pathlib, sys
path, key = sys.argv[1], sys.argv[2]
p = pathlib.Path(path); out = []; seen = False
for line in p.read_text().splitlines():
    if line.strip().startswith(key + "="):
        out.append(f"{key}={os.environ['KEYVAL']}"); seen = True
    else:
        out.append(line)
if not seen: out.append(f"{key}={os.environ['KEYVAL']}")
p.write_text("\n".join(out) + "\n")
PY
  fi
  echo "stored $var (${#key} chars)"
fi

chown root:agent "$F"
chmod 640 "$F"
systemctl restart trio-agent.service || true
sleep 2
echo "service: $(systemctl is-active trio-agent.service)"
if [ "$name" != "bot" ] && [ "$name" != "chat" ]; then
  echo "--- live check ---"
  cd /opt/trio-agent && sudo -u agent -H /usr/bin/python3 -m trio_agent llm --limits 2>&1 | sed 's/^/  /'
fi
echo "never share this file: sudo cat $F   <- do not run that on a phone"
KEYSCRIPT
chmod 755 /usr/local/bin/trio-agent-key
echo "ok"

# -------------------------------------------------------------- sudo policy
say "sudo policy (/etc/sudoers.d/trio-agent)"
SUDOERS=/etc/sudoers.d/trio-agent
cat > "$SUDOERS.tmp" <<'RULES'
# TRIO ops agent - the complete list of things the Telegram bot may execute.
# Anything else in the app directory is unreachable from the agent user.
Cmnd_Alias TRIO_READ = /opt/trio/bin/trio-status, /opt/trio/bin/trio-logs, \
                       /opt/trio/bin/trio-read, /opt/trio/bin/trio-help, \
                       /opt/trio/bin/trio-dryrun, /opt/trio/bin/trio-research
Cmnd_Alias TRIO_ACT  = /opt/trio/bin/trio-flatten, /opt/trio/bin/trio-live-on, \
                       /opt/trio/bin/trio-live-off, /opt/trio/bin/trio-probe, \
                       /opt/trio/bin/trio-timer
agent ALL=(trio) NOPASSWD: TRIO_READ
agent ALL=(root) NOPASSWD: TRIO_ACT
RULES
visudo -cf "$SUDOERS.tmp" >/dev/null || { echo "sudoers syntax error, not installed"; exit 1; }
install -m 440 -o root -g root "$SUDOERS.tmp" "$SUDOERS"
rm -f "$SUDOERS.tmp"
echo "installed: $(grep -c '^agent ' "$SUDOERS") grant lines"

# --------------------------------------------------------------- systemd unit
say "service"
install -m 644 -o root -g root "$UNIT_SRC" /etc/systemd/system/trio-agent.service
systemctl daemon-reload
systemctl enable trio-agent.service >/dev/null 2>&1 || true
echo "unit installed (enabled at boot)"

# ------------------------------------------------------------------- verify
cat > /usr/local/bin/trio-agent <<'SHIM'
#!/usr/bin/env bash
# Root-only convenience wrapper:  sudo trio-agent check | selftest | llm | rules
cd /opt/trio-agent || exit 1
exec sudo -u agent -H /usr/bin/python3 -m trio_agent "$@"
SHIM
chmod 755 /usr/local/bin/trio-agent

say "self check (as $AGENT)"
if ( cd "$DEST" && sudo -u "$AGENT" -H /usr/bin/python3 -m trio_agent check ) 2>&1 | sed 's/^/  /'; then
  :
else
  echo "self check failed - fix the above before starting"
  exit 1
fi

say "tool smoke test (read-only, safe)"
( cd "$DEST" && sudo -u "$AGENT" -H /usr/bin/python3 -m trio_agent selftest ) 2>&1 | sed 's/^/  /' || true

if [ "${TRIO_AGENT_NO_START:-0}" = "1" ]; then
  say "installed but NOT started (TRIO_AGENT_NO_START=1)"
  exit 0
fi

say "start"
systemctl restart trio-agent.service
sleep 3
systemctl --no-pager --lines=12 status trio-agent.service || true

cat <<'DONE'

----------------------------------------------------------------
trio-agent installed.

  systemctl status trio-agent      service health
  journalctl -u trio-agent -f      live log
  sudo trio-agent check            config + bot identity
  sudo trio-agent llm              test the free LLM keys
  sudo trio-agent llm --limits     print each provider's real rate-limit headers
  sudo trio-agent selftest         read-only tool smoke test

Send /help to the bot from the allowed chat.
----------------------------------------------------------------
DONE
