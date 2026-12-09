#!/usr/bin/env bash
# start_live_daily.sh - server entrypoint (Ubuntu)
# Safe by default: preflight only unless you pass --live.
#
# Usage:
#   bash deploy/start_live_daily.sh --preflight-only
#   bash deploy/start_live_daily.sh --dry-run --once        # safe smoke
#   bash deploy/start_live_daily.sh --live                  # REAL ORDERS
#
# The script refuses to start without .env present.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

export PYTHONIOENCODING=utf-8
export TRIO_MARKET_DATA_PROVIDER="${TRIO_MARKET_DATA_PROVIDER:-zerodha}"
export TRADING_MODE="${TRADING_MODE:-options_intraday}"
export TRIO_OPTIONS_SCAN_UNDERLYINGS="${TRIO_OPTIONS_SCAN_UNDERLYINGS:-NIFTY}"
export TZ="${TZ:-Asia/Kolkata}"

PY="${PY:-$ROOT/.venv/bin/python}"
LOGDIR="${LOGDIR:-$ROOT/output}"
mkdir -p "$LOGDIR" "$ROOT/runtime"

DATE_IST="$(TZ=Asia/Kolkata date +%F)"
LOG="$LOGDIR/session_${DATE_IST}_server.log"
PRELOG="$LOGDIR/preflight_${DATE_IST}_server.log"

echo "=== TRIO daily start $(TZ=Asia/Kolkata date '+%F %T %Z') ===" | tee -a "$LOG"
echo "root=$ROOT python=$PY" | tee -a "$LOG"

if [ ! -f "$ROOT/.env" ]; then
  echo "FATAL: $ROOT/.env missing. Copy .env.example and fill Zerodha keys." | tee -a "$LOG"
  exit 2
fi

# --preflight-only is the safe default mode for operators.
MODE="--preflight-only"
EXTRA=()
for arg in "$@"; do
  case "$arg" in
    --live) MODE="--live" ;;
    --preflight-only) MODE="--preflight-only" ;;
    --dry-run|--once|--force) EXTRA+=("$arg") ;;
    *) EXTRA+=("$arg") ;;
  esac
done

# Always do a read-only preflight log first (even in --live mode run_daily does it too,
# but this keeps a clean preflight artifact).
"$PY" -u scripts/weekday_live.py --preflight --weekday-live "$DATE_IST" --underlyings NIFTY \
  > "$PRELOG" 2>&1 || true
echo "--- preflight ---" >> "$LOG"
tail -n 40 "$PRELOG" >> "$LOG" || true

if grep -Eqi "BLOCKED|BELOW FLOOR|FAILED|MISSING" "$PRELOG"; then
  echo "PREFLIGHT FAILED - not starting. See $PRELOG" | tee -a "$LOG"
  exit 1
fi

echo "Preflight OK. Mode=$MODE" | tee -a "$LOG"
exec "$PY" -u deploy/run_daily.py --date "$DATE_IST" --underlyings NIFTY $MODE "${EXTRA[@]}" >> "$LOG" 2>&1