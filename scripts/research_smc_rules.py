"""Objective SMC/ICT rules -> NIFTY backtest (5m spot index data).

NO 1-minute data exists in this repo (see CLAUDE.md notes), so these are 5m
implementations of the six schematic building blocks in the reel:

  BOS / CHoCH : fractal swing pivots (k bars each side), close-through breaks
  Liquidity   : pivot highs/lows + equal-high/equal-low clusters (within tol)
  Order Block : last opposite-close candle before the impulsive BOS candle
  FVG         : 3-candle displacement gap, mitigation = price trades into it
  Sweep entry : liquidity cleared through a zone, then CHoCH confirms reversal
  SMT         : a NEAR zone is swept first (traps early entries), then the
                EXTREME unmitigated zone is tapped -> trade the extreme
  AMD         : consolidation range -> false break (manipulation) -> failure
                back through the midpoint -> trade true distribution direction

One trade per session per family, next-bar-open entries, explicit index levels
for stop/target, stop checked before target on same-bar touches.

Vehicles:
  IDX = index points, no costs (raw edge)
  FUT = NIFTY futures, lot 50 -> 75 (2024-11-20), STT/brokerage/slippage
  OPT = ATM weekly BS IV14%, intraday theta, repo costs, risk-sized

Usage:  python scripts/research_smc_rules.py
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

import research_own_strategy as rs  # noqa: E402
import research_nifty_opt_vs_fut as of  # noqa: E402
from research_fib_golden_zone2 import (  # noqa: E402
    build_sessions, stats, ts, split, by_year,
)

IV = of.IV
LOT = of.LOT
STEP = of.STEP
RISK_BUDGET = of.RISK_BUDGET
MAX_PREMIUM = of.MAX_PREMIUM
GATE_MIN, CUTOFF_MIN, FLAT_MIN = rs.GATE_MIN, rs.CUTOFF_MIN, rs.FLAT_MIN
TRAIN_END = rs.TRAIN_END


@dataclass
class Plan:
    entry_idx: int
    long_: bool
    stop: float
    target: float
    tag: str
    risk: float
    rr: float


@dataclass
class Trade:
    day: str
    side: str
    entry_ts: str
    exit_ts: str
    entry: float
    exit: float
    pnl: float
    reason: str
    risk: float
    tag: str
    vehicle: str


# ---------------------------------------------------------------------------
# Structure
# ---------------------------------------------------------------------------

def pivots(high: np.ndarray, low: np.ndarray, k: int
           ) -> tuple[np.ndarray, np.ndarray]:
    n = len(high)
    ph = np.zeros(n, dtype=bool)
    pl = np.zeros(n, dtype=bool)
    for i in range(k, n - k):
        if high[i] == np.max(high[i - k:i + k + 1]) and high[i] > high[i - k]:
            ph[i] = True
        if low[i] == np.min(low[i - k:i + k + 1]) and low[i] < low[i - k]:
            pl[i] = True
    return ph, pl


def analyze(sess: Dict[str, Any], k: int = 2) -> Dict[str, Any]:
    h, l, c, o = sess["high"], sess["low"], sess["close"], sess["open"]
    n = len(c)
    ph, pl = pivots(h, l, k)
    atr = sess["atr"]
    atr_ref = float(atr[min(10, n - 1)])
    if not np.isfinite(atr_ref):
        atr_ref = float(np.nanmean(np.abs(h - l)[:20])) or 10.0

    # confirmed swing levels (pivot at j usable at j+k only)
    lsh = np.full(n, np.nan)
    lsl = np.full(n, np.nan)
    last_h = last_l = np.nan
    for i in range(n):
        j = i - k
        if j >= 0:
            if ph[j]:
                last_h = float(h[j])
            if pl[j]:
                last_l = float(l[j])
        lsh[i], lsl[i] = last_h, last_l

    trend = 0
    event = ["" for _ in range(n)]
    bos_idx: List[int] = []
    for i in range(1, n):
        if np.isfinite(lsh[i - 1]) and c[i] > lsh[i - 1]:
            event[i] = "choch_up" if trend == -1 else "bos_up"
            trend = 1
            if event[i] == "bos_up":
                bos_idx.append(i)
        elif np.isfinite(lsl[i - 1]) and c[i] < lsl[i - 1]:
            event[i] = "choch_dn" if trend == 1 else "bos_dn"
            trend = -1
            if event[i] == "bos_dn":
                bos_idx.append(i)

    # order blocks created at each BOS: last opposite-close candle before it
    obs: List[Dict[str, Any]] = []
    for b in bos_idx:
        start = max(0, b - 10)
        if event[b] == "bos_up":
            cand = [j for j in range(start, b) if c[j] < o[j]]
            if cand:
                j = cand[-1]
                obs.append({"i": j, "lo": float(l[j]), "hi": float(h[j]),
                            "dir": 1, "bos": b})
        else:
            cand = [j for j in range(start, b) if c[j] > o[j]]
            if cand:
                j = cand[-1]
                obs.append({"i": j, "lo": float(l[j]), "hi": float(h[j]),
                            "dir": -1, "bos": b})

    # fair value gaps (3-candle displacement)
    fvgs: List[Dict[str, Any]] = []
    for i in range(2, n):
        if float(l[i]) > float(h[i - 2]):
            fvgs.append({"i": i - 1, "lo": float(h[i - 2]),
                         "hi": float(l[i]), "dir": 1})
        elif float(h[i]) < float(l[i - 2]):
            fvgs.append({"i": i - 1, "lo": float(h[i]),
                         "hi": float(l[i - 2]), "dir": -1})

    # equal highs / equal lows (liquidity clusters) within 0.15 ATR
    tol = 0.15 * atr_ref
    eq_hi: List[float] = []
    eq_lo: List[float] = []
    for i in range(n):
        if ph[i]:
            nearby = [float(h[j]) for j in range(n)
                      if ph[j] and j != i and abs(float(h[j]) - float(h[i])) <= tol]
            if nearby:
                eq_hi.append(float(h[i]))
        if pl[i]:
            nearby = [float(l[j]) for j in range(n)
                      if pl[j] and j != i and abs(float(l[j]) - float(l[i])) <= tol]
            if nearby:
                eq_lo.append(float(l[i]))

    return {"h": h, "l": l, "c": c, "o": o, "n": n, "atr": atr_ref,
            "ph": ph, "pl": pl, "lsh": lsh, "lsl": lsl, "event": event,
            "trend": trend, "obs": obs, "fvgs": fvgs,
            "eq_hi": eq_hi, "eq_lo": eq_lo}


def recent_target(a: Dict[str, Any], i: int, long_: bool, fallback: float) -> float:
    """Closest pivot beyond entry in the trade direction, or fallback."""
    cands = []
    for j in range(max(0, i - 40), i):
        if long_ and a["ph"][j] and float(a["h"][j]) > a["c"][i]:
            cands.append(float(a["h"][j]))
        if not long_ and a["pl"][j] and float(a["l"][j]) < a["c"][i]:
            cands.append(float(a["l"][j]))
    if long_:
        return max(cands) if cands else fallback
    return min(cands) if cands else fallback


def sweep_plan(a: Dict[str, Any], i: int, *, long_: bool,
               zones: Sequence[Dict[str, Any]], require_two: bool,
               min_rr: float, max_lookback: int = 60) -> Optional[Plan]:
    """Zone swept (price cleared it) then CHoCH confirms the reversal."""
    h, l, c, o = a["h"], a["l"], a["c"], a["o"]
    n = a["n"]
    if i + 1 >= n:
        return None
    start = max(8, i - max_lookback)
    swept: List[Dict[str, Any]] = []
    for z in zones:
        if z["dir"] != (1 if long_ else -1):
            continue
        if not (start <= z["i"] < i):
            continue
        # price traded through the far side of the zone (liquidity cleared)
        if long_ and np.min(l[z["i"] + 1:i + 1]) <= z["lo"]:
            swept.append(z)
        if not long_ and np.max(h[z["i"] + 1:i + 1]) >= z["hi"]:
            swept.append(z)
    if not swept:
        return None
    if require_two and len(swept) < 2:
        return None
    # extreme = the deepest zone in the direction of the trade
    z = (min(swept, key=lambda x: x["lo"]) if long_
         else max(swept, key=lambda x: x["hi"]))
    wick = float(np.min(l[start:i + 1])) if long_ else float(np.max(h[start:i + 1]))
    stop = (z["lo"] - 0.1 * a["atr"]) if long_ else (z["hi"] + 0.1 * a["atr"])
    if long_:
        stop = min(stop, wick - 0.05 * a["atr"])
    else:
        stop = max(stop, wick + 0.05 * a["atr"])
    entry = float(o[i + 1])
    risk = (entry - stop) if long_ else (stop - entry)
    if risk < 2.0 or risk > 0.06 * entry:
        return None
    tgt = recent_target(a, i, long_,
                        entry + (2.0 * risk if long_ else -2.0 * risk))
    rr = abs(tgt - entry) / risk
    if (long_ and tgt <= entry) or (not long_ and tgt >= entry):
        return None
    if rr < min_rr:
        return None
    return Plan(i + 1, long_, stop, tgt, z.get("kind", "zone"), risk, rr)


def plan_smc(a: Dict[str, Any], *, zone_kind: str, require_two: bool,
             min_rr: float) -> Optional[Plan]:
    n = a["n"]
    for i in range(max(12, GATE_MIN), min(n - 2, CUTOFF_MIN)):
        ev = a["event"][i]
        if zone_kind == "ob":
            zones = a["obs"]
        elif zone_kind == "fvg":
            zones = a["fvgs"]
        else:
            zones = a["obs"]
        for z in zones:
            z["kind"] = zone_kind
        if ev == "choch_up":
            p = sweep_plan(a, i, long_=True, zones=zones,
                           require_two=require_two, min_rr=min_rr)
            if p:
                return p
        elif ev == "choch_dn":
            p = sweep_plan(a, i, long_=False, zones=zones,
                           require_two=require_two, min_rr=min_rr)
            if p:
                return p
    return None


def plan_amd(a: Dict[str, Any], *, range_bars: int = 12,
             manip_bars: int = 24, min_rr: float = 1.0) -> Optional[Plan]:
    """Accumulation -> Manipulation (false break) -> Distribution."""
    h, l, c, o = a["h"], a["l"], a["c"], a["o"]
    n = a["n"]
    if n <= manip_bars + 4:
        return None
    rng_hi = float(np.max(h[:range_bars]))
    rng_lo = float(np.min(l[:range_bars]))
    mid = (rng_hi + rng_lo) / 2.0
    width = rng_hi - rng_lo
    if width < max(15.0, 0.5 * a["atr"]):
        return None
    for i in range(range_bars, min(n - 2, manip_bars + 20)):
        tm = i * 5  # minutes since 09:15; 5m bars
        if tm < GATE_MIN or tm > CUTOFF_MIN:
            continue
        # manipulation wick beyond the range that failed to hold
        up = float(h[i]) > rng_hi and c[i] < rng_hi
        dn = float(l[i]) < rng_lo and c[i] > rng_lo
        if not (up or dn):
            continue
        # distribution: close back through the midpoint, opposite the sweep
        for j in range(i + 1, min(n - 1, i + 8)):
            if up and c[j] < mid:
                stop = float(np.max(h[i:j + 1])) + 0.1 * a["atr"]
                entry = float(o[j + 1])
                risk = stop - entry
                tgt = rng_lo - 0.5 * width
            elif dn and c[j] > mid:
                stop = float(np.min(l[i:j + 1])) - 0.1 * a["atr"]
                entry = float(o[j + 1])
                risk = entry - stop
                tgt = rng_hi + 0.5 * width
            else:
                continue
            if risk < 2.0 or risk > 0.06 * entry:
                break
            rr = abs(tgt - entry) / risk
            if rr < min_rr:
                break
            return Plan(j + 1, dn, stop, tgt, "amd", risk, rr)
    return None


# ---------------------------------------------------------------------------
# Vehicle simulation
# ---------------------------------------------------------------------------

def run_vehicle(sessions: Sequence[Dict[str, Any]], plans: Sequence[Optional[Plan]],
                vehicle: str, max_hold: int = 12) -> List[Trade]:
    rows: List[Trade] = []
    for s, p in zip(sessions, plans):
        if not p:
            continue
        o, h, l, c, tm = s["open"], s["high"], s["low"], s["close"], s["times"]
        n = len(c)
        i = p.entry_idx
        if i >= n - 1 or int(tm[i]) < GATE_MIN or int(tm[i]) > CUTOFF_MIN:
            continue
        entry = float(o[i])
        stop, tgt = p.stop, p.target
        if (p.long_ and not (stop < entry < tgt)) or (
                not p.long_ and not (tgt < entry < stop)):
            continue
        exit_idx, reason = min(n - 1, i + max_hold), "time"
        for j in range(i, min(n, i + max_hold + 1)):
            if (p.long_ and float(l[j]) <= stop) or (
                    not p.long_ and float(h[j]) >= stop):
                exit_idx, reason = j, "stop"
                break
            if (p.long_ and float(h[j]) >= tgt) or (
                    not p.long_ and float(l[j]) <= tgt):
                exit_idx, reason = j, "target"
                break
            if int(tm[j]) >= FLAT_MIN:
                exit_idx, reason = j, "flat"
                break
        ex_level = stop if reason == "stop" else (
            tgt if reason == "target" else float(c[exit_idx]))

        if vehicle == "IDX":
            gross = (ex_level - entry) if p.long_ else (entry - ex_level)
            pnl, qty = gross, 0
        elif vehicle == "FUT":
            gross = (ex_level - entry) if p.long_ else (entry - ex_level)
            qty = 75 if date.fromisoformat(s["day"]) >= date(2024, 11, 20) else 50
            pnl = gross * qty - of.futures_cost(entry, ex_level, qty)
        elif vehicle == "OPT":
            kind = "CE" if p.long_ else "PE"
            strike = round(entry / STEP) * STEP
            yrs = of.years_left(s["dte"], float(tm[i]))
            prem = of.bs(entry, strike, yrs, kind)
            stop_prem = of.bs(stop, strike, yrs, kind)
            frac = float(min(max((prem - stop_prem) / prem, 0.05), 0.60))
            rpl = prem * frac * LOT
            lots = min(int(RISK_BUDGET / rpl) if rpl else 0,
                       int(MAX_PREMIUM / (prem * LOT)) if prem else 0)
            if lots <= 0:
                continue
            qty = LOT * lots
            yrs_j = of.years_left(s["dte"], float(tm[exit_idx]))
            exit_px = of.bs(ex_level, strike, yrs_j, kind)
            pnl = (exit_px - prem) * qty - rs.costs(prem, exit_px, lots)
            entry, ex_level = prem, exit_px
        else:
            raise ValueError(vehicle)

        rows.append(Trade(s["day"], "L" if p.long_ else "S", ts(s, i),
                          ts(s, exit_idx), entry, ex_level, pnl, reason,
                          p.risk, p.tag, vehicle))
    return rows


FAMILIES = {
    "OB sweep + CHoCH": lambda a: plan_smc(
        a, zone_kind="ob", require_two=False, min_rr=1.0),
    "FVG sweep + CHoCH": lambda a: plan_smc(
        a, zone_kind="fvg", require_two=False, min_rr=1.0),
    "SMT trap + extreme OB": lambda a: plan_smc(
        a, zone_kind="ob", require_two=True, min_rr=1.0),
    "OB sweep (2R min)": lambda a: plan_smc(
        a, zone_kind="ob", require_two=False, min_rr=2.0),
    "AMD power-of-3": lambda a: plan_amd(a),
}


def main() -> int:
    frame = rs.load_frame()
    sessions = build_sessions(frame)
    print(f"sessions={len(sessions)}  {sessions[0]['day']} .. {sessions[-1]['day']}")
    print("DATA: NIFTY 5m index only. SMC rules on 5m, not 1m.\n")

    report: Dict[str, Any] = {"data_note": "5m NIFTY index; no 1m data in repo",
                              "families": {}}
    for name, fn in FAMILIES.items():
        analyzed = [analyze(s, k=2) for s in sessions]
        plans = [fn(a) for a in analyzed]
        per_veh = {}
        for veh in ("IDX", "FUT", "OPT"):
            rows = run_vehicle(sessions, plans, veh, max_hold=12)
            tr, te = split(rows)
            per_veh[veh] = {"full": stats(rows, veh),
                            "train": stats(tr, "train"),
                            "test": stats(te, "test"),
                            "yearly": by_year(rows)}
        report["families"][name] = per_veh
        print(name)
        for veh in ("IDX", "FUT", "OPT"):
            f = per_veh[veh]["full"]
            t_ = per_veh[veh]["test"]
            if not f.get("trades"):
                print(f"  {veh:<4} no trades")
                continue
            print(f"  {veh:<4} n={f['trades']:>4} win={f['win_rate']:>5.1f}% "
                  f"net={f['net']:>10,} PF={f['pf']:>5.2f} "
                  f"DD={f['max_dd']:>10,} avg={f['avg']:>7,} t={f['t']:>6.2f} "
                  f"| test n={t_.get('trades', 0)} net={t_.get('net', 0):>9,} "
                  f"PF={t_.get('pf', 0)}")
        print(f"  yearly OPT: {per_veh['OPT']['yearly']}")
        print(f"  reasons   : {per_veh['OPT']['full'].get('reasons')}\n")

    path = ROOT / "output" / "smc_rules_20261204.json"
    path.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    print(f"Saved: {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
