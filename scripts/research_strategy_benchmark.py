"""Research-only: benchmark intraday option sleeves against the live ORB book.

Uses the same cached NIFTY 5m bars and BS option/P&L engine as the ORB delay
study.  Every sleeve is run under the live-shaped policy: first entry allowed
from 09:45, max 2 entries/day, max 2 open positions, one position per
underlying, loss-only 300s cooldown, and a configurable post-first-exit delay
for the second entry.  Nothing here writes live config or places orders.

Usage:
    python scripts/research_strategy_benchmark.py
"""

from __future__ import annotations

import json
import sys
from collections import defaultdict
from datetime import date, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import backtest_orb_post_expiry as bpe  # noqa: E402
import backtest_orb_retest_v2 as engine  # noqa: E402

from strategies.mean_reversion_strategy import MeanReversionStrategy  # noqa: E402
from strategies.momentum_continuation_strategy import MomentumContinuationStrategy  # noqa: E402
from strategies.opening_range_reversion_strategy import OpeningRangeReversionStrategy  # noqa: E402
from strategies.orb_retest_strategy import OrbRetestStrategy  # noqa: E402
from strategies.orb_smt_strategy import OrbSmtStrategy  # noqa: E402
from strategies.orb_strategy import OrbStrategy  # noqa: E402
from strategies.smc_liquidity_strategy import SmcLiquidityStrategy  # noqa: E402
from strategies.trend_pullback_strategy import TrendPullbackStrategy  # noqa: E402
from strategies.volatility_breakout_strategy import VolatilityBreakoutStrategy  # noqa: E402

IST = timezone(timedelta(hours=5, minutes=30))
START, END = date(2026, 7, 6), date(2026, 11, 20)
GATE_MIN = 30          # 09:45 IST, same as live ORB
DELAY_SECONDS = 1200   # 20-minute second-entry delay, same as live
LOSS_COOLDOWN = 300
MAX_DAILY = 2
MAX_OPEN = 2
TEST_SESSIONS = 30


def collect_signals(strategy: Any, candles: List[Dict[str, Any]], name: str,
                    lot: int, step: int, simple: bool = False) -> Dict[int, str]:
    specs = {"lot_size": lot, "strike_step": step,
             "expiry_preference": "weekly"}
    out: Dict[int, str] = {}
    for i in range(3, len(candles)):
        try:
            sig = (strategy.evaluate_signal(candles, i) if simple
                   else strategy.evaluate_signal(candles, i, specs, name))
        except Exception:
            continue
        if not getattr(sig, "allowed", False):
            continue
        kind = str(getattr(sig, "option_type", "") or "").upper()
        if kind in {"CE", "PE"}:
            out[i] = kind
    return out


def select_policy(candidates: List[Dict[str, Any]], *,
                  delay_seconds: int = DELAY_SECONDS,
                  max_daily: int = MAX_DAILY,
                  max_open: int = MAX_OPEN) -> List[Dict[str, Any]]:
    """Greedy chronological selection with live-shaped caps and 2nd delay."""
    ordered = sorted(candidates, key=lambda t: (
        pd.Timestamp(t["entry_ts"]), engine.PRIORITY.get(t["strategy"], 9)))
    open_positions: List[Dict[str, Any]] = []
    entries_by_day: Dict[str, int] = defaultdict(int)
    last_by_key: Dict[Tuple[str, str], Dict[str, Any]] = {}
    first_exit: Dict[Tuple[str, str, str], pd.Timestamp] = {}
    accepted: List[Dict[str, Any]] = []

    for trade in ordered:
        entry = pd.Timestamp(trade["entry_ts"])
        day = trade["day"]
        key = (trade["strategy"], trade["symbol"])
        day_key = (day, trade["strategy"], trade["symbol"])
        open_positions = [p for p in open_positions if p["exit_ts"] > entry]
        if entries_by_day[day] >= max_daily:
            continue
        if len(open_positions) >= max_open:
            continue
        if any(p["symbol"] == trade["symbol"] for p in open_positions):
            continue
        if entries_by_day[day] == 1 and delay_seconds > 0:
            fx = first_exit.get(day_key)
            if fx is None:
                continue
            elapsed = (entry - fx).total_seconds()
            if elapsed >= 0 and elapsed < delay_seconds:
                continue
        last = last_by_key.get(key)
        if last is not None and last["pnl"] < 0:
            elapsed = (entry - pd.Timestamp(last["exit_ts"])).total_seconds()
            if elapsed < LOSS_COOLDOWN:
                continue
        accepted.append(trade)
        open_positions.append({
            "symbol": trade["symbol"],
            "exit_ts": pd.Timestamp(trade["exit_ts"]),
        })
        entries_by_day[day] += 1
        first_exit.setdefault(day_key, pd.Timestamp(trade["exit_ts"]))
        last_by_key[key] = trade
    return accepted


def main() -> int:
    frame = bpe.fetch_index_5m("NIFTY", START, END, use_cache=True)
    sessions = bpe.session_dates(frame)
    expiries = bpe.weekly_expiries(sessions, sessions[0], sessions[-1])
    try:
        futures = bpe.listed_future_expiries(sessions[-1])
    except Exception:
        futures = []
    dte = bpe.dte_by_day(sessions, list(expiries) + list(futures))
    candles = engine.to_candles(frame, "NIFTY")
    meta = dict(engine.SYMBOLS["^NSEI"], vol=0.14,
                dte_by_day=dte, actual_dte=True)

    sleeves: Dict[str, Tuple[Any, bool]] = {
        "ORB": (OrbStrategy(lot_size=65, orb_confirm_closes=2), False),
        "ORB-Retest": (OrbRetestStrategy(lot_size=65), False),
        "ORB-SMT": (OrbSmtStrategy(lot_size=65, orb_confirm_closes=2), False),
        "MeanReversion": (MeanReversionStrategy(), True),
        "OpeningRangeReversion": (OpeningRangeReversionStrategy(), False),
        "SMCLiquidity": (SmcLiquidityStrategy(), False),
        "MomentumContinuation": (MomentumContinuationStrategy(lot_size=65), False),
        "TrendPullback": (TrendPullbackStrategy(lot_size=65), False),
        "VolatilityBreakout": (VolatilityBreakoutStrategy(lot_size=65), False),
    }

    candidates: Dict[str, List[Dict[str, Any]]] = {}
    for label, (strategy, simple) in sleeves.items():
        signals = collect_signals(strategy, candles, "NIFTY", 65, 50,
                                  simple=simple)
        candidates[label] = engine.build_candidates(
            candles, signals, meta, strategy=label, earliest_min=GATE_MIN)
        print(f"{label:<22} raw_signals={len(signals):>5} "
              f"candidates={len(candidates[label]):>5}")

    test_days = set(str(s) for s in sessions[-TEST_SESSIONS:])
    train_days = set(str(s) for s in sessions[:-TEST_SESSIONS])

    results: Dict[str, Dict[str, Any]] = {}
    for label, cands in candidates.items():
        for delay, tag in ((0, "no_delay"), (DELAY_SECONDS, "20m_delay")):
            trades = select_policy(cands, delay_seconds=delay)
            key = f"{label}|{tag}"
            results[key] = {
                "full": engine.stats(trades, key),
                "train": engine.stats([t for t in trades if t["day"] in train_days], key),
                "test": engine.stats([t for t in trades if t["day"] in test_days], key),
                "trades": trades,
            }

    def fmt(s: Dict[str, Any]) -> str:
        pf = "inf" if s["profit_factor"] == float("inf") else f"{s['profit_factor']:.2f}"
        return (f"{s['trades']:>4}{s['win_rate']:>7.1f}%{s['net']:>11,.0f}"
                f"{pf:>7}{s['max_dd']:>11,.0f}{s['avg']:>9,.0f}")

    lines: List[str] = []
    lines.append("# Strategy benchmark vs live ORB — research only")
    lines.append("")
    lines.append(f"Window: {sessions[0]} .. {sessions[-1]} "
                 f"({len(sessions)} NIFTY 5m sessions). "
                 f"Train: {len(train_days)}, test (out-of-sample): {len(test_days)}.")
    lines.append("Policy: ORB-style 09:45 gate, max 2 entries/day, max 2 open, "
                 "one position per underlying, loss-only 300s cooldown. "
                 "Option model: ATM Black-Scholes with actual DTE, 14% IV, "
                 "stop -20%, target +30%, hard flat 15:10, costs + 1 tick/side.")
    lines.append("")
    for split in ("full", "train", "test"):
        lines.append(f"## {split.upper()}")
        lines.append("")
        lines.append("| Sleeve | Policy | Trades | Win% | Net Rs | PF | MaxDD | Avg |")
        lines.append("|---|---|---:|---:|---:|---:|---:|---:|")
        for label in sleeves:
            for tag in ("no_delay", "20m_delay"):
                s = results[f"{label}|{tag}"][split]
                pf = "inf" if s["profit_factor"] == float("inf") else f"{s['profit_factor']:.2f}"
                lines.append(f"| {label} | {tag} | {s['trades']} | "
                             f"{s['win_rate']:.1f}% | {s['net']:,.0f} | {pf} | "
                             f"{s['max_dd']:,.0f} | {s['avg']:,.0f} |")
        lines.append("")

    out_md = ROOT / "output" / "strategy_benchmark_20261204.md"
    out_md.write_text("\n".join(lines), encoding="utf-8")

    artifact = {
        "window": {"start": str(sessions[0]), "end": str(sessions[-1]),
                   "sessions": len(sessions)},
        "train_sessions": len(train_days),
        "test_sessions": len(test_days),
        "policy": {"gate_min": GATE_MIN, "delay_seconds": DELAY_SECONDS,
                   "max_daily": MAX_DAILY, "max_open": MAX_OPEN,
                   "loss_cooldown": LOSS_COOLDOWN},
        "results": {k: {p: v[p] for p in ("full", "train", "test")}
                    for k, v in results.items()},
    }
    out_json = ROOT / "output" / "strategy_benchmark_20261204.json"
    out_json.write_text(json.dumps(artifact, indent=2, default=str),
                        encoding="utf-8")

    print("\nFULL WINDOW (20m second-entry delay):")
    print(f"{'Sleeve':<22}{'n':>4}{'win%':>7}{'net':>11}{'PF':>7}{'DD':>11}{'avg':>9}")
    for label in sleeves:
        s = results[f"{label}|20m_delay"]["full"]
        print(f"{label:<22}{fmt(s)}")

    print("\nOUT-OF-SAMPLE TEST (20m second-entry delay):")
    print(f"{'Sleeve':<22}{'n':>4}{'win%':>7}{'net':>11}{'PF':>7}{'DD':>11}{'avg':>9}")
    for label in sleeves:
        s = results[f"{label}|20m_delay"]["test"]
        print(f"{label:<22}{fmt(s)}")

    print(f"\nSaved: {out_md}")
    print(f"Saved: {out_json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
