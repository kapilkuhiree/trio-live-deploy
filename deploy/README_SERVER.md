# TRIO server-ready deploy bundle
#
# What this is
#   A clean copy of the repo with server scripts. It does NOT modify your
#   original workspace:  C:\Users\Kapil Kuhire\Downloads\TRIO_IMPLEMENTATION-main
#
# What it solves
#   - hardcoded 2026-12-02 date in the old .cmd   ->  run_daily.py injects TODAY (IST)
#   - weekend / holiday start                       ->  exits quietly, no orders
#   - stale Kite token                              ->  preflight BLOCKED, no orders
#   - "will it run daily?"                          ->  yes, when scheduled; token stays manual
#
# What it DOES NOT solve (by design)
#   - Kite access token expires every morning. You must refresh it. No safe
#     hands-off way exists without building a redirect endpoint.
#   - It does NOT place live orders until you pass --live and confirm WEEKDAY-LIVE.
#
# Quick start on the server (Ubuntu, Mumbai, static IPv4 whitelisted in Kite)
#   1) Copy this folder to /opt/trio  (and put your .env there; .env is NOT copied)
#   2) bash deploy/provision_ubuntu.sh          # installs Python 3.11 venv + deps
#   3) Edit /opt/trio/.env with your ZERODHA_* keys and TELEGRAM_* (never commit it)
#   4) Whitelist the server IPv4 in Kite developer console
#   5) Each morning before 09:15:
#        cd /opt/trio && .venv/bin/python scripts/kite_token_refresh.py
#   6) Test one dry run:
#        cd /opt/trio && bash deploy/start_live_daily.sh --dry-run --once
#   7) Install the systemd timer:
#        sudo bash deploy/install_systemd.sh
#   8) Enable the healthcheck (optional but recommended): edit HEALTHCHECK_URL in
#        /etc/trio-live.env then: sudo systemctl daemon-reload
#
# Daily shape
#   09:10  timer fires run_daily.py
#   09:10  not a trading day?  -> exit 0, silent
#   09:10  token stale?        -> preflight BLOCKED, exit 1, alert
#   09:12  preflight PASS      -> live loop (ORB only, cap 2, flat 15:10)
#   15:10  hard flat, exits cleanly
#
# Safety rules (keep these)
#   - ONE host per trading day. Never run laptop and server the same day.
#   - Keep your laptop IP whitelisted too, but do not run both.
#   - The stop is client-side (no broker-side GTT). If the host dies mid-trade,
#     the position is unprotected up to premium paid. Use a reliable VPS.
#   - State lives at $TRIO_OPTIONS_INTRADAY_STATE_PATH (see trio-live.service).
#   - To resume after a crash with an open position:
#        .venv/bin/python scripts/weekday_live.py --resume --weekday-live $(date -I) --confirm WEEKDAY-LIVE
#   - To flatten manually:
#        .venv/bin/python scripts/weekday_live.py --flatten
#
# Operator shims (install once, then use short commands from a phone)
#   sudo bash deploy/install_trio_tools.sh    -> /opt/trio/bin/trio-* + /usr/local/bin shims
#   sudo bash deploy/install_trio_agent.sh    -> Telegram ops agent (trio-agent.service)
#   sudo bash deploy/install_trio_research.sh -> overnight research lab timers
#
# Research lab (read-only: it cannot place, modify or cancel an order)
#   data : /opt/trio/research/{index,options_slim,options_analytics}.sqlite3
#   code : /opt/trio/research_lab  (runs on /opt/trio/.venv/bin/python)
#   out  : /opt/trio/research/leaderboard.md + leaderboard.json
#   cmd  : sudo trio-research status | digest | verify NIFTY | sweep | download
#   timer: trio-research.timer        Mon-Fri 16:05  sweep --configs 400 + verify
#          trio-research-digest.timer Mon-Fri 23:30  Telegram digest
#   guard: /opt/trio/bin/trio-research-window refuses any start before 16:00 IST,
#          so a manual `systemctl start` during market hours is a no-op.
#   Note : the sweep needs the index history (`trio-research download`), which
#          needs a live Kite token. No token = old data, clearly reported.
#
# The research verdict is evidence, not a signal. A row only becomes a
# candidate after 100+ dev trades, stable folds, a frozen holdout, a drawdown
# cap, AND a real-premium re-run with stress. Anything less prints
# "insufficient evidence" on purpose.
