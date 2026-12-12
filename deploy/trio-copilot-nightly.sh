#!/usr/bin/env bash
# TRIO Autonomous Evening Co-Pilot & Research Brief (21:00 IST)
set -euo pipefail
export TZ=Asia/Kolkata PYTHONIOENCODING=utf-8
export SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt
export REQUESTS_CA_BUNDLE=/etc/ssl/certs/ca-certificates.crt
cd /opt/trio

F=/etc/trio-agent/agent.env
if [ ! -r "$F" ]; then exit 0; fi
TOKEN=$(awk -F= '$1=="TRIO_AGENT_BOT_TOKEN"{print substr($0,index($0,"=")+1)}' "$F" | tr -d '"' | tr -d "'")
CHAT=$(awk -F= '$1=="TRIO_AGENT_CHAT_ID"{print substr($0,index($0,"=")+1)}' "$F" | tr -d '"' | tr -d "'")
[ -n "$TOKEN" ] && [ -n "$CHAT" ] || exit 0

DIGEST=$(/opt/trio/bin/trio-research digest 2>&1 || echo "Research lab offline")
STATUS=$(/opt/trio/bin/trio-status 2>&1 || echo "Status unavailable")

# Ensure variables are exported for the subshell execution
export SSL_CERT_FILE REQUESTS_CA_BUNDLE

REPORT=$(.venv/bin/python3 -c "
import os
from agents.trio_agent.config import Config
from agents.trio_agent.llm import LLM
from agents.trio_agent.store import Store
from agents.trio_agent.bot import SYSTEM

cfg = Config()
store = Store(cfg.db_path)
llm = LLM(cfg.providers, store, lambda: '2026-12-11')
prompt = '''AUTONOMOUS EVENING CO-PILOT BRIEF (21:00 IST):
Review the research lab leaderboard and system status below, and write an elite quantitative evening debrief for the trader. Summarize the top strategy candidates, analyze risk metrics, and provide professional insights for tomorrow's session.

Research Digest:
$DIGEST

System Status:
$STATUS
'''
msgs = [{'role': 'system', 'content': SYSTEM}, {'role': 'user', 'content': prompt}]
try:
    print(llm.chat(msgs, max_tokens=900))
except Exception as e:
    print('Autonomous brief error:', e)
" 2>&1 || echo "Autonomous LLM brief generation failed.")

BODY=$(mktemp)
CFG=$(mktemp)
trap 'rm -f "$BODY" "$CFG"' EXIT
printf 'TRIO AUTONOMOUS EVENING CO-PILOT BRIEF\n\n%s' "$REPORT" > "$BODY"
chmod 600 "$BODY" "$CFG"
printf 'url = "https://api.telegram.org/bot%s/sendMessage"\n' "$TOKEN" > "$CFG"
printf 'silent\nshow-error\nmax-time = 30\n' >> "$CFG"
curl --config "$CFG" \
  --data-urlencode "chat_id=$CHAT" \
  --data-urlencode "text@$BODY" >/dev/null \
  && echo "Autonomous copilot brief sent successfully."
