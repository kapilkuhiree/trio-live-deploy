"""Backtest: 1m-style "Fibonacci Golden Zone breakdown" adapted to 5m data.

DATA NOTE
---------
There is NO 1-minute NIFTY data in this repo. The only real price history is
`output/expiry_study/nifty_5m_2019_2026.pkl` (NIFTY index, 5-minute, 2019-2026).

So this is a 5-minute analogue of the described 1m strategy, not the 1m
strategy itself. On 1m the opening impulse / pullback / rejection candle are
finer; on 5m they are coarser and the stop is wider. Results are labelled
"5m analogue" throughout.

STRATEGY (faithful to the description)
--------------------------------------
Per session:
  1. DAY HIGH = highest high in the first `impulse_bars` bars.
     DAY LOW  = lowest low from that high to the bar where the first pullback
     begins (minimum low before price retraces back above the 38.2% level).
  2. Fibonacci retracement: 100% = DAY HIGH, 0% = DAY LOW.
  3. Wait for price to retrace into the GOLDEN ZONE [50%, 61.8%].
  4. Confluence: fast EMA < medium EMA (bearish slope/cross) at the touch, and
     the retrace bar closes below the fast EMA.
  5. Enter SHORT (buy PE) on the next bar open once a bearish rejection candle
     prints in the zone: close below 50% level and close below fast EMA.
  6. Stop = just above 61.8% (the index level of 61.8%).
  7. Target = DAY LOW broken by `target_mult` of the risk (default 1.0 = DAY LOW
     itself, i.e. the described "break below DAY LOW into fresh lows").
  8. Trail/hold: while below fast EMA after breaking DAY LOW, keep holding until
     target/time/flat; a close back above fast EMA after DAY LOW break exits.

Vehicle: ATM weekly PE priced by BS (IV 14%, intraday theta). Same cost/risk
model as the other NIFTY option backtests in this repo.

Usage:
    python scripts/research_fib_golden_zone.py
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import numpy as np
import pandas as pd

import research_own_strategy as rs  # noqa: E402

LOT = rs.LOT
STEP = rs.STEP
IV = rs.IV
RISK_BUDGET = rs.RISK_BUDGET
MAX_PREMIUM = rs.MAX_PREMIUM
GATE_MIN = rs.GATE_MIN
CUTOFF_MIN = rs.CUTOFF_MIN
FLAT_MIN = rs.FLAT_MIN
TRAIN_END = rs.TRAIN_END


@dataclass
class Trade:
    day: str
    entry_ts: str
    exit_ts: str
    entry: float
    exit: float
    qty: int
    pnl: float
    reason: str
    risk: float
    fib50: float
    fib618: float
    day_low: float


def ema(values: np.ndarray, span: int) -> np.ndarray:
    out = np.full(len(values), np.nan)
    alpha = 2.0 / (span + 1.0)
    acc = None
    for i, v in enumerate(values):
        acc = v if acc is None else acc + alpha * (v - acc)
        out[i] = acc
    return out


def build_sessions(frame: pd.DataFrame) -> List[Dict[str, Any]]:
    base = rs.build_sessions(frame)
    # add EMAs per session
    for s in base:
        c = s["close"]
        s["ema_fast"] = ema(c, 9)
        s["ema_mid"] = ema(c, 21)
        s["ema_slow"] = ema(c, 50)
    return base


def find_setup(sess: Dict[str, Any], impulse_bars: int = 6) -> Optional[Dict[str, Any]]:
    """Return DAY HIGH/LOW and fib levels, or None."""
    h, l, c = sess["high"], sess["low"], sess["close"]
    n = len(c)
    if n < impulse_bars + 20:
        return None
    # DAY HIGH = highest high in first impulse_bars
    hi_idx = int(np.argmax(h[:impulse_bars]))
    day_high = float(h[hi_idx])
    # DAY LOW = lowest low from hi_idx forward until price retraces above 38.2%
    if hi_idx >= n - 2:
        return None
    leg = day_high - float(np.min(l[hi_idx:impulse_bars + 2]))
    if leg <= 0:
        return None
    # find the pullback low: min low after hi_idx while we haven't reclaimed 38.2
    retrace_382 = day_high - 0.382 * (day_high - float(np.min(l[hi_idx:impulse_bars + 6])))
    lo_idx = hi_idx + 1
    day_low = float(l[lo_idx])
    for i in range(hi_idx + 1, min(n, impulse_bars + 12)):
        if l[i] < day_low:
            day_low = float(l[i])
            lo_idx = i
        # once we retrace meaningfully above day_low, stop scanning for the low
        if c[i] > day_low + 0.5 * (day_high - day_low):
            break
    if day_high - day_low < 20:   # too small to be meaningful
        return None
    rng = day_high - day_low
    return {
        "hi_idx": hi_idx,
        "lo_idx": lo_idx,
        "day_high": day_high,
        "day_low": day_low,
        "fib50": day_high - 0.50 * rng,
        "fib618": day_high - 0.618 * rng,
        "rng": rng,
    }


def simulate(sessions: Sequence[Dict[str, Any]], *, impulse_bars: int = 6,
             target_mode: str = "daylow", ema_confirm: bool = True,
             rr_target: float = 1.0) -> List[Trade]:
    out: List[Trade] = []
    for sess in sessions:
        setup = find_setup(sess, impulse_bars)
        if not setup:
            continue
        o, h, l, c, times = (sess["open"], sess["high"], sess["low"],
                             sess["close"], sess["times"])
        n = len(c)
        fib50, fib618 = setup["fib50"], setup["fib618"]
        day_low = setup["day_low"]
        day_high = setup["day_high"]

        # find rejection entry: bar closes inside/below zone with bearish confirm
        entry_idx = None
        for i in range(max(setup["lo_idx"] + 1, 6), n - 1):
            t = int(times[i])
            if t < GATE_MIN or t > CUTOFF_MIN:
                continue
            # touched golden zone
            if not (h[i] >= fib50 and l[i] <= fib618):
                # also accept touch that reaches into the zone
                if not (h[i] >= fib50 and h[i] <= day_high):
                    continue
            in_zone = h[i] >= fib50 and c[i] <= fib618 and c[i] >= day_low
            touched_zone = h[i] >= fib50 and h[i] <= fib618 + 0.2 * (fib618 - fib50)
            if not (in_zone or touched_zone):
                continue
            # bearish rejection: close below 50% level
            if not (c[i] < fib50 and c[i] < o[i]):
                continue
            # EMA confluence
            if ema_confirm:
                if np.isnan(sess["ema_fast"][i]) or np.isnan(sess["ema_mid"][i]):
                    continue
                if not (sess["ema_fast"][i] < sess["ema_mid"][i]):
                    continue
                if not (c[i] < sess["ema_fast"][i]):
                    continue
            entry_idx = i + 1
            break

        if entry_idx is None or entry_idx >= n:
            continue

        spot = float(o[entry_idx])
        if spot <= 0:
            continue
        strike = round(spot / STEP) * STEP
        yrs = rs.years_left_like = None
        # price PE (bearish trade)
        t_entry = int(times[entry_idx])
        yrs = max(sess["dte"] - t_entry / 1440.0, 30.0 / 1440.0) / 365.0
        prem = rs.bs_price(spot, strike, yrs, IV, "PE")
        if prem <= 0:
            continue
        # option stop: premium when index is at fib618 (adverse for PE = index up)
        stop_idx_level = fib618
        stop_yrs = yrs
        stop_prem = rs.bs_price(stop_idx_level, strike, stop_yrs, IV, "PE")
        stop_frac = max((prem - stop_prem) / prem, 0.05) if prem > 0 else 0.2
        stop_frac = min(stop_frac, 0.60)
        risk_per_lot = prem * stop_frac * LOT
        by_risk = int(RISK_BUDGET / risk_per_lot) if risk_per_lot > 0 else 0
        by_prem = int(MAX_PREMIUM / (prem * LOT))
        lots = max(0, min(by_risk, by_prem))
        if lots <= 0:
            continue
        qty = LOT * lots
        risk = risk_per_lot * lots

        # target: index at DAY LOW (or RR multiple of index risk)
        if target_mode == "daylow":
            target_idx_level = day_low
        else:
            idx_risk = fib618 - spot
            target_idx_level = spot - rr_target * idx_risk

        broke_day_low = False
        reason = "eod"
        exit_prem = prem
        exit_ts = f"{sess['day']}T15:25"
        for j in range(entry_idx, n):
            t = int(times[j])
            yrs_j = max(sess["dte"] - t / 1440.0, 30.0 / 1440.0) / 365.0
            p_at_high = rs.bs_price(float(h[j]), strike, yrs_j, IV, "PE")  # index up = PE down
            p_at_low = rs.bs_price(float(l[j]), strike, yrs_j, IV, "PE")    # index down = PE up
            # stop: index hit fib618
            if h[j] >= fib618:
                reason, exit_prem = "stop", p_at_high
                exit_ts = f"{sess['day']}T{t // 60 + 9:02d}:{t % 60:02d}"
                break
            # target: index hit target
            if l[j] <= target_idx_level:
                reason, exit_prem = "target", p_at_low
                exit_ts = f"{sess['day']}T{t // 60 + 9:02d}:{t % 60:02d}"
                break
            if l[j] <= day_low:
                broke_day_low = True
            # trail after day-low break: close back above fast EMA exits
            if broke_day_low and ema_confirm and not np.isnan(sess["ema_fast"][j]):
                if c[j] > sess["ema_fast"][j]:
                    exit_prem = rs.bs_price(float(c[j]), strike, yrs_j, IV, "PE")
                    reason = "trail"
                    exit_ts = f"{sess['day']}T{t // 60 + 9:02d}:{t % 60:02d}"
                    break
            if t >= FLAT_MIN:
                exit_prem = rs.bs_price(float(c[j]), strike, yrs_j, IV, "PE")
                reason = "flat"
                exit_ts = f"{sess['day']}T{t // 60 + 9:02d}:{t % 60:02d}"
                break
        else:
            j = n - 1
            t = int(times[j])
            yrs_j = max(sess["dte"] - t / 1440.0, 30.0 / 1440.0) / 365.0
            exit_prem = rs.bs_price(float(c[j]), strike, yrs_j, IV, "PE")

        pnl = (exit_prem - prem) * qty - rs.costs(prem, exit_prem, lots)
        out.append(Trade(sess["day"],
                         f"{sess['day']}T{t_entry // 60 + 9:02d}:{t_entry % 60:02d}",
                         exit_ts, prem, exit_prem, qty, pnl, reason, risk,
                         fib50, fib618, day_low))
    return out


def stats(trades: Sequence[Trade]) -> Dict[str, Any]:
    n = len(trades)
    if not n:
        return {"trades": 0}
    pn = [t.pnl for t in trades]
    wins = [p for p in pn if p > 0]
    losses = [p for p in pn if p <= 0]
    cum = peak = dd = 0.0
    for t in sorted(trades, key=lambda x: x.exit_ts):
        cum += t.pnl
        peak = max(peak, cum)
        dd = min(dd, cum - peak)
    gw, gl = sum(wins), -sum(losses)
    mean = sum(pn) / n
    std = (sum((p - mean) ** 2 for p in pn) / (n - 1)) ** 0.5 if n > 1 else 0.0
    reasons: Dict[str, int] = {}
    for t in trades:
        reasons[t.reason] = reasons.get(t.reason, 0) + 1
    return {
        "trades": n, "win_rate": round(len(wins) / n * 100, 1),
        "net": round(sum(pn)), "pf": round(gw / gl, 2) if gl else 0.0,
        "max_dd": round(dd), "avg": round(mean),
        "avg_win": round(sum(wins) / len(wins)) if wins else 0,
        "avg_loss": round(sum(losses) / len(losses)) if losses else 0,
        "t": round(mean / (std / n ** 0.5), 2) if std else 0.0,
        "reasons": reasons,
    }


def main() -> int:
    frame = rs.load_frame()
    sessions = build_sessions(frame)
    print(f"sessions={len(sessions)}  {sessions[0]['day']} .. {sessions[-1]['day']}")
    print("NOTE: no 1-minute data in repo. This is a 5-minute analogue.\n")

    variants = [
        ("5m analogue: EMA confirm, target=DAY LOW", dict(impulse_bars=6, target_mode="daylow", ema_confirm=True)),
        ("5m analogue: EMA confirm, target=1.5R",    dict(impulse_bars=6, target_mode="rr", ema_confirm=True, rr_target=1.5)),
        ("5m analogue: no EMA confirm, target=DAY LOW", dict(impulse_bars=6, target_mode="daylow", ema_confirm=False)),
        ("5m analogue: wider impulse (9 bars)",      dict(impulse_bars=9, target_mode="daylow", ema_confirm=True)),
    ]

    rows = []
    for name, kw in variants:
        trades = simulate(sessions, **kw)
        train = [t for t in trades if date.fromisoformat(t.day) <= TRAIN_END]
        test = [t for t in trades if date.fromisoformat(t.day) > TRAIN_END]
        row = {"name": name, "full": stats(trades), "train": stats(train), "test": stats(test)}
        rows.append(row)
        print(name)
        for k, s in (("FULL", row["full"]), ("TRAIN", row["train"]), ("TEST", row["test"])):
            if s.get("trades", 0) == 0:
                print(f"  {k:<5} trades=0")
                continue
            print(f"  {k:<5} n={s['trades']:>4} win={s['win_rate']:>5.1f}% net={s['net']:>10,} "
                  f"PF={s['pf']:>5.2f} DD={s['max_dd']:>10,} avg={s['avg']:>7,}  reasons={s['reasons']}")
        print()

    out = ROOT / "output" / "fib_golden_zone_5m_20261204.json"
    out.write_text(json.dumps(rows, indent=2, default=str), encoding="utf-8")
    print(f"Saved: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
