#!/usr/bin/env python3
"""Daily wrapper for TRIO weekday live session.

What it does
  - computes today's date in IST
  - refuses quietly on weekends / configured NSE holidays
  - runs read-only preflight
  - optionally starts the live runner (ONLY with --live)

It NEVER places orders unless --live is passed.  Even with --live it still
requires the typed confirm and the preflight must pass.

Examples (run from repo root, e.g. /opt/trio)
  .venv/bin/python deploy/run_daily.py --preflight-only
  .venv/bin/python deploy/run_daily.py --dry-run --once        # safe smoke
  .venv/bin/python deploy/run_daily.py --live                  # REAL ORDERS

Environment
  TRIO_MARKET_DATA_PROVIDER=zerodha  (set by start_live_daily.sh)
  ZERODHA_API_KEY / ZERODHA_API_SECRET / ZERODHA_ACCESS_TOKEN in .env
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import urllib.request
from datetime import datetime, timezone, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

IST = timezone(timedelta(hours=5, minutes=30))
CONFIRM = "WEEKDAY-LIVE"


def _today_ist() -> str:
    return datetime.now(IST).date().isoformat()


def _is_trading_day(date_iso: str) -> tuple[bool, str]:
    # Local import so this script can still print a useful error if deps missing.
    from src.utils import load_config
    from src.market_clock import market_clock_from_config
    cfg = load_config()
    clock = market_clock_from_config(cfg)
    # Use noon IST on the target date so the calendar check is unambiguous.
    dt = datetime.fromisoformat(date_iso).replace(hour=12, minute=0, tzinfo=IST)
    if not clock.is_trading_day(dt):
        return False, f"{date_iso} is not an NSE trading day (weekend/holiday)"
    if not clock.valid:
        return False, f"invalid market clock: {clock.error}"
    return True, "ok"


def _run(cmd: list[str]) -> int:
    print("+ " + " ".join(cmd), flush=True)
    return subprocess.call(cmd, cwd=str(ROOT))


def _healthcheck(kind: str = "") -> None:
    """Ping the dead-man's-switch (healthchecks.io) if HEALTHCHECK_URL is set.

    kind: ""      -> success ping (also used for deliberate holiday/weekend skip)
          "start" -> run has started
          "fail"  -> preflight/session failed, raise an alert on the phone
    """
    base = (os.environ.get("HEALTHCHECK_URL") or "").strip()
    if not base:
        return
    url = base.rstrip("/") + (f"/{kind}" if kind else "")
    try:
        with urllib.request.urlopen(url, timeout=5) as resp:
            resp.read(1)
    except Exception as exc:  # never let monitoring break trading
        print(f"healthcheck ping failed ({kind or 'ok'}): {exc}", flush=True)
    else:
        print(f"healthcheck ping ok ({kind or 'ok'})", flush=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="TRIO daily live-session wrapper")
    parser.add_argument("--date", default=None,
                        help="session date YYYY-MM-DD (default: today IST)")
    parser.add_argument("--underlyings", default="NIFTY")
    parser.add_argument("--interval", type=float, default=10.0)
    parser.add_argument("--python", default=sys.executable,
                        help="python executable (default: current interpreter)")
    parser.add_argument("--preflight-only", action="store_true",
                        help="run preflight and exit (no orders)")
    parser.add_argument("--dry-run", action="store_true",
                        help="pass --dry-run to the live runner")
    parser.add_argument("--once", action="store_true",
                        help="pass --once to the live runner")
    parser.add_argument("--live", action="store_true",
                        help="ALLOW REAL ORDERS. Without this flag the wrapper "
                             "runs preflight only.")
    parser.add_argument("--force", action="store_true",
                        help="run even if calendar says non-trading day (DANGEROUS)")
    args = parser.parse_args(argv)

    os.chdir(ROOT)
    # Load .env the same way the runner does.
    from src.utils import load_env
    load_env()

    date_iso = args.date or _today_ist()
    print(f"today_ist={_today_ist()} session_date={date_iso} live={args.live} dry_run={args.dry_run}")
    _healthcheck("start")

    ok, reason = _is_trading_day(date_iso)
    if not ok and not args.force:
        print(f"SKIP: {reason}")
        _healthcheck("")  # deliberate skip: no alert needed
        return 0
    if not ok and args.force:
        print(f"WARNING: forcing run on non-trading day: {reason}")

    base = [args.python, "-u", "scripts/weekday_live.py",
            "--weekday-live", date_iso,
            "--underlyings", args.underlyings]

    # 1) Preflight (read-only). Abort on failure.
    pre = base + ["--preflight"]
    rc = _run(pre)
    if rc != 0:
        print(f"PREFLIGHT FAILED (exit {rc}) - not starting live session.")
        _healthcheck("fail")
        return rc

    if args.preflight_only or not args.live:
        if not args.live:
            print("Preflight OK. Not starting live session (pass --live to place real orders).")
        else:
            print("Preflight OK (--preflight-only).")
        _healthcheck("")
        return 0

    # 2) Live run. --confirm is required by weekday_live.py; we pass it only
    # when --live was explicitly requested.
    live = base + ["--interval", str(args.interval), "--confirm", CONFIRM]
    if args.dry_run:
        live.append("--dry-run")
    if args.once:
        live.append("--once")
    print("Starting LIVE runner (real orders possible if not --dry-run).")
    rc = _run(live)
    _healthcheck("" if rc == 0 else "fail")
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
