"""Research-only: ORB second-entry policy variants on the cached NIFTY 5m data.

The live book takes two ORB entries per day and, since 2026-12-04, waits 1200s
after the first exit before the second entry.  This harness keeps the first
entry exactly as-is and only changes what the *second* entry must look like, to
see whether any variant improves on the deployed 20-minute delay.

Nothing here touches config, live state or orders.

Usage:
    python scripts/research_orb_policy_variants.py
"""

from __future__ import annotations

import json
import sys
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import backtest_orb_post_expiry as bpe  # noqa: E402
import backtest_orb_retest_v2 as engine  # noqa: E402
from strategies.orb_strategy import OrbStrategy  # noqa: E402

START, END = date(2026, 7, 6), date(2026, 11, 20)
GATE_MIN = 30           # 09:45 IST
LOSS_COOLDOWN = 300
MAX_DAILY = 2
MAX_OPEN = 2


def orb_candidates() -> Tuple[List[Dict[str, Any]], List[str]]:
    frame = bpe.fetch_index_5m("NIFTY", START, END, use_cache=True)
    sessions = bpe.session_dates(frame)
    expiries = bpe.weekly_expiries(sessions, sessions[0], sessions[-1])
    try:
        futures = bpe.listed_future_expiries(sessions[-1])
    except Exception:
        futures = []
    dte = bpe.dte_by_day(sessions, list(expiries) + list(futures))
    candles = engine.to_candles(frame, "NIFTY")
    meta = dict(engine.SYMBOLS["^NSEI"], vol=0.14, dte_by_day=dte, actual_dte=True)

    strategy = OrbStrategy(lot_size=65, orb_confirm_closes=2)
    specs = {"lot_size": 65, "strike_step": 50, "expiry_preference": "weekly"}
    signals: Dict[int, str] = {}
    for i in range(3, len(candles)):
        try:
            sig = strategy.evaluate_signal(candles, i, specs, "NIFTY")
        except Exception:
            continue
        if not getattr(sig, "allowed", False):
            continue
        kind = str(getattr(sig, "option_type", "") or "").upper()
        if kind in {"CE", "PE"}:
            signals[i] = kind
    cands = engine.build_candidates(
        candles, signals, meta, strategy="orb", earliest_min=GATE_MIN)
    return cands, [str(s) for s in sessions]


def select(
    candidates: List[Dict[str, Any]],
    *,
    delay_seconds: int = 1200,
    max_daily: int = MAX_DAILY,
    second_filter: Optional[Callable[[Dict[str, Any], Dict[str, Any], float], bool]] = None,
) -> List[Dict[str, Any]]:
    """Chronological selection; ``second_filter`` vets the 2nd entry of a day."""
    ordered = sorted(candidates, key=lambda t: pd.Timestamp(t["entry_ts"]))
    open_positions: List[Dict[str, Any]] = []
    entries_by_day: Dict[str, int] = defaultdict(int)
    first_trade: Dict[str, Dict[str, Any]] = {}
    first_exit: Dict[str, pd.Timestamp] = {}
    last_trade: Dict[str, Dict[str, Any]] = {}
    accepted: List[Dict[str, Any]] = []

    for trade in ordered:
        entry = pd.Timestamp(trade["entry_ts"])
        day = trade["day"]
        open_positions = [p for p in open_positions if p["exit_ts"] > entry]
        if entries_by_day[day] >= max_daily:
            continue
        if len(open_positions) >= MAX_OPEN:
            continue
        if any(p["symbol"] == trade["symbol"] for p in open_positions):
            continue
        last = last_trade.get(trade["symbol"])
        if last is not None and last["pnl"] < 0:
            if (entry - pd.Timestamp(last["exit_ts"])).total_seconds() < LOSS_COOLDOWN:
                continue
        if entries_by_day[day] == 1:
            fx = first_exit.get(trade["day"])
            if fx is None:
                continue
            elapsed = (entry - fx).total_seconds()
            if elapsed < 0 or elapsed < delay_seconds:
                continue
            if second_filter is not None:
                if not second_filter(first_trade[trade["day"]], trade, elapsed):
                    continue
        accepted.append(trade)
        open_positions.append({
            "symbol": trade["symbol"],
            "exit_ts": pd.Timestamp(trade["exit_ts"]),
        })
        entries_by_day[day] += 1
        first_trade.setdefault(day, trade)
        first_exit.setdefault(day, pd.Timestamp(trade["exit_ts"]))
        last_trade[trade["symbol"]] = trade
    return accepted


def month_breakdown(trades: List[Dict[str, Any]]) -> Dict[str, float]:
    out: Dict[str, float] = defaultdict(float)
    for t in trades:
        out[t["day"][:7]] += t["pnl"]
    return dict(sorted(out.items()))


def main() -> int:
    for flag, attr in (("--stop", "STOP_FRACTION"), ("--target", "TARGET_FRACTION")):
        if flag in sys.argv:
            value = float(sys.argv[sys.argv.index(flag) + 1])
            setattr(engine, attr, value)
            print(f"exit model override: {attr}={value}")
    cands, sessions = orb_candidates()
    print(f"sessions={len(sessions)}  orb_candidates={len(cands)}")

    def opposite(first: Dict[str, Any], second: Dict[str, Any], _elapsed: float) -> bool:
        return first["kind"] != second["kind"]

    def same(first: Dict[str, Any], second: Dict[str, Any], _elapsed: float) -> bool:
        return first["kind"] == second["kind"]

    def after_loss(first: Dict[str, Any], _s: Dict[str, Any], _e: float) -> bool:
        return first["pnl"] < 0

    def after_win(first: Dict[str, Any], _s: Dict[str, Any], _e: float) -> bool:
        return first["pnl"] > 0

    def within(minutes: int):
        def _f(_first: Dict[str, Any], _s: Dict[str, Any], elapsed: float) -> bool:
            return elapsed <= minutes * 60
        return _f

    def after_win_same(first: Dict[str, Any], second: Dict[str, Any], _e: float) -> bool:
        return first["pnl"] > 0 and first["kind"] == second["kind"]

    def after_win_within(first: Dict[str, Any], _s: Dict[str, Any], e: float) -> bool:
        return first["pnl"] > 0 and e <= 3600

    def after_win_same_within(first: Dict[str, Any], second: Dict[str, Any], e: float) -> bool:
        return first["pnl"] > 0 and first["kind"] == second["kind"] and e <= 3600

    def same_within(first: Dict[str, Any], second: Dict[str, Any], e: float) -> bool:
        return first["kind"] == second["kind"] and e <= 3600

    variants: List[Tuple[str, Dict[str, Any]]] = [
        ("first entry only", dict(delay_seconds=0, max_daily=1)),
        ("2/day, no delay", dict(delay_seconds=0)),
        ("2/day, 10m delay", dict(delay_seconds=600)),
        ("2/day, 20m delay (LIVE)", dict(delay_seconds=1200)),
        ("2/day, 20m, opposite side", dict(delay_seconds=1200, second_filter=opposite)),
        ("2/day, 20m, same side", dict(delay_seconds=1200, second_filter=same)),
        ("2/day, 20m, after first loss", dict(delay_seconds=1200, second_filter=after_loss)),
        ("2/day, 20m, after first win", dict(delay_seconds=1200, second_filter=after_win)),
        ("2/day, 20m, within 60m of exit", dict(delay_seconds=1200, second_filter=within(60))),
        ("2/day, 30m delay", dict(delay_seconds=1800)),
        ("2/day, 45m delay", dict(delay_seconds=2700)),
        ("2/day, 60m delay", dict(delay_seconds=3600)),
        ("2/day, 10m, after first win", dict(delay_seconds=600, second_filter=after_win)),
        ("2/day, 20m, win+same side", dict(delay_seconds=1200, second_filter=after_win_same)),
        ("2/day, 20m, win+within 60m", dict(delay_seconds=1200, second_filter=after_win_within)),
        ("2/day, 20m, win+same+60m", dict(delay_seconds=1200, second_filter=after_win_same_within)),
        ("2/day, 20m, same+60m", dict(delay_seconds=1200, second_filter=same_within)),
        ("2/day, no delay, after first win", dict(delay_seconds=0, second_filter=after_win)),
        ("2/day, no delay, within 60m", dict(delay_seconds=0, second_filter=within(60))),
        ("2/day, 5m delay", dict(delay_seconds=300)),
        ("2/day, 10m, same side", dict(delay_seconds=600, second_filter=same)),
    ]

    results: Dict[str, Dict[str, Any]] = {}
    trades_by_variant: Dict[str, List[Dict[str, Any]]] = {}
    for label, kwargs in variants:
        trades = select(cands, **kwargs)
        trades_by_variant[label] = trades
        results[label] = engine.stats(trades, label)

    header = (f"{'Variant':<34}{'n':>5}{'win%':>7}{'net':>11}{'PF':>7}"
              f"{'MaxDD':>11}{'avg':>9}{'2nd':>5}{'2ndNet':>10}")
    print("\n" + header)
    print("-" * len(header))
    for label, _ in variants:
        s = results[label]
        trades = trades_by_variant[label]
        second: List[Dict[str, Any]] = []
        per_day = defaultdict(list)
        for t in trades:
            per_day[t["day"]].append(t)
        for day_trades in per_day.values():
            day_trades.sort(key=lambda t: pd.Timestamp(t["entry_ts"]))
            second.extend(day_trades[1:])
        second_net = sum(t["pnl"] for t in second)
        pf = "inf" if s["profit_factor"] == float("inf") else f"{s['profit_factor']:.2f}"
        print(f"{label:<34}{s['trades']:>5}{s['win_rate']:>6.1f}%{s['net']:>11,.0f}"
              f"{pf:>7}{s['max_dd']:>11,.0f}{s['avg']:>9,.0f}"
              f"{len(second):>5}{second_net:>10,.0f}")

    print("\nMONTHLY NET (Rs)")
    months = sorted({t["day"][:7] for trades in trades_by_variant.values() for t in trades})
    print(f"{'Variant':<34}" + "".join(f"{m:>10}" for m in months))
    for label, _ in variants:
        mb = month_breakdown(trades_by_variant[label])
        print(f"{label:<34}" + "".join(f"{mb.get(m, 0.0):>10,.0f}" for m in months))

    print("\nLAST 30 SESSIONS (out-of-sample)")
    test_days = set(sessions[-30:])
    print(f"{'Variant':<34}{'n':>5}{'net':>11}{'win%':>7}")
    for label, _ in variants:
        trades = [t for t in trades_by_variant[label] if t["day"] in test_days]
        s = engine.stats(trades, label)
        print(f"{label:<34}{s['trades']:>5}{s['net']:>11,.0f}{s['win_rate']:>6.1f}%")

    out = {
        "window": {"start": str(START), "end": str(END), "sessions": len(sessions)},
        "policy": {"gate_min": GATE_MIN, "max_daily": MAX_DAILY,
                   "max_open": MAX_OPEN, "loss_cooldown": LOSS_COOLDOWN},
        "results": {label: results[label] for label, _ in variants},
        "monthly": {label: month_breakdown(trades_by_variant[label])
                    for label, _ in variants},
    }
    path = ROOT / "output" / "orb_policy_variants_20261204.json"
    path.write_text(json.dumps(out, indent=2, default=str), encoding="utf-8")
    print(f"\nSaved: {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
