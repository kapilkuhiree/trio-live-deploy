"""Fibonacci Golden Zone (50-61.8%) rejection/breakdown - NIFTY backtest.

DATA NOTE
---------
There is NO 1-minute NIFTY history in this repo. The only real intraday series
is output/expiry_study/nifty_5m_2019_2026.pkl (NIFTY spot index, 5m,
2019-01-01 .. 2026-11-19, 1,945 sessions). Everything here is a *5-minute
analogue* of the 1-minute strategy the user described: the rules are the same,
the candles are 5x coarser and the stop is wider in points.

STRATEGY (as described, 5m-adapted)
-----------------------------------
Per session:
  1. Opening impulse = first 6 bars (09:15-09:45). DAY HIGH / DAY LOW of that
     window. A short setup needs high printed before low (down impulse); a long
     setup needs low before high (up impulse).
  2. Fib retracement 100% -> 0% from impulse extreme to the other extreme.
  3. Golden zone = 50.0%-61.8% band.
  4. Wait for price to trade back into the zone, then a rejection candle:
     short = close below 50% level, bearish bar, close below fast MA, ribbon
     (9<21<50) bearish, RSI(14) < 50. Long is the mirror.
  5. Enter at next bar open. Stop just beyond 61.8%. Target = DAY LOW / DAY
     HIGH (the described "break into fresh lows"), or measured move, or nR.
  6. Optional trail: after the edge breaks, hold while price stays on the
     trade side of the fast MA.

Vehicles:
  * INDEX  : points, no costs (raw edge check).
  * FUT    : NIFTY futures, 75 qty, STT/brokerage/exchange/GST/stamp + 0.25pt
             slippage per side (same model as research_nifty_opt_vs_fut.py).
  * OPT    : ATM weekly BS, IV 14%, intraday theta, repo cost model, sized to
             ~Rs 7,000 risk / Rs 18,000 premium cap.

Run:
    python scripts/research_fib_golden_zone2.py
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

import research_own_strategy as rs  # noqa: E402
from research_nifty_opt_vs_fut import (  # noqa: E402
    LOT, STEP, IV, RISK_BUDGET, MAX_PREMIUM, GATE_MIN, CUTOFF_MIN, FLAT_MIN,
    TRAIN_END, futures_cost, years_left, bs,
)

FUT_LOT = 75
FUT_LOT_SWITCH = date(2024, 11, 20)  # NIFTY futures lot 50 -> 75
FUT_LOT_OLD = 50


def fut_lot(day: str) -> int:
    return FUT_LOT if date.fromisoformat(day) >= FUT_LOT_SWITCH else FUT_LOT_OLD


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
    vehicle: str
    qty: int = 0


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
    for s in base:
        c = s["close"]
        s["ema_fast"] = ema(c, 9)
        s["ema_mid"] = ema(c, 21)
        s["ema_slow"] = ema(c, 50)
    return base


def zone(sess: Dict[str, Any], first_bars: int, min_leg_atr: float
         ) -> Optional[Dict[str, Any]]:
    h, l = sess["high"], sess["low"]
    n = len(h)
    if n < first_bars + 12:
        return None
    w_hi, w_lo = h[:first_bars], l[:first_bars]
    hi_idx, lo_idx = int(np.argmax(w_hi)), int(np.argmin(w_lo))
    hi, lo = float(w_hi[hi_idx]), float(w_lo[lo_idx])
    leg = hi - lo
    if leg <= 0:
        return None
    atr = sess["atr"]
    atr_ref = float(atr[first_bars]) if np.isfinite(atr[first_bars]) else np.nan
    min_leg = max(15.0, min_leg_atr * atr_ref) if np.isfinite(atr_ref) else 15.0
    if leg < min_leg:
        return None
    return {"hi": hi, "lo": lo, "leg": leg, "hi_idx": hi_idx, "lo_idx": lo_idx,
            "fib50": hi - 0.50 * leg, "fib618": hi - 0.618 * leg,
            "down": hi_idx < lo_idx, "up": lo_idx < hi_idx}


def ts(sess: Dict[str, Any], i: int) -> str:
    tm = int(sess["times"][i])
    return f"{sess['day']}T{9 + tm // 60:02d}:{tm % 60:02d}"


def decide(sess: Dict[str, Any], z: Dict[str, Any], *, side: str,
           confirm: str, stop_buffer: float, target: str, rr: float,
           trail: bool, max_hold: int, entry_filter: Any = None
           ) -> Optional[Dict[str, Any]]:
    """Return entry/exit bar indices + index levels, or None."""
    o, h, l, c, t = (sess["open"], sess["high"], sess["low"], sess["close"],
                     sess["times"])
    fast, mid, slow = sess["ema_fast"], sess["ema_mid"], sess["ema_slow"]
    rsi = sess["rsi"]
    n = len(c)
    fib50, fib618, lo, hi, leg = (z["fib50"], z["fib618"], z["lo"], z["hi"],
                                  z["leg"])
    long_ = side == "long"
    start = max(z["hi_idx"], z["lo_idx"]) + 1
    start = max(start, 4)

    entry_idx: Optional[int] = None
    for i in range(start, n - 1):
        tm = int(t[i])
        if tm < GATE_MIN or tm > CUTOFF_MIN:
            continue
        if not (h[i] >= fib50 and l[i] <= fib618):
            continue
        if long_:
            if not (c[i] > fib50 and c[i] > o[i]):
                continue
        else:
            if not (c[i] < fib50 and c[i] < o[i]):
                continue
        if confirm in ("ema", "ribbon", "rsi", "ema_rsi", "ribbon_rsi"):
            if np.isnan(fast[i]):
                continue
            if (long_ and not c[i] > fast[i]) or (not long_ and not c[i] < fast[i]):
                continue
        if confirm in ("ribbon", "ribbon_rsi"):
            m, s_ = mid[i], slow[i]
            if np.isnan(m) or np.isnan(s_):
                continue
            if long_ and not (fast[i] > m > s_):
                continue
            if not long_ and not (fast[i] < m < s_):
                continue
        if confirm in ("rsi", "ema_rsi", "ribbon_rsi"):
            if np.isnan(rsi[i]):
                continue
            if (long_ and not rsi[i] > 50) or (not long_ and not rsi[i] < 50):
                continue
        if entry_filter and not entry_filter(sess, i):
            continue
        entry_idx = i + 1
        break
    if entry_idx is None:
        return None

    entry = float(o[entry_idx])
    stop = (fib618 - stop_buffer * leg) if long_ else (fib618 + stop_buffer * leg)
    if (long_ and stop >= entry) or (not long_ and stop <= entry):
        return None
    risk = abs(stop - entry)
    if risk < 2.0:
        return None

    if target == "dayedge":
        tgt = hi if long_ else lo
    elif target == "opposite":
        tgt = lo if long_ else hi
    elif target == "measured":
        tgt = (hi + 0.5 * leg) if long_ else (lo - 0.5 * leg)
    elif target == "rr":
        tgt = entry + rr * risk if long_ else entry - rr * risk
    else:
        raise ValueError(target)
    # A target behind the fill is not a target (price already past the edge).
    if (long_ and tgt <= entry) or (not long_ and tgt >= entry):
        return None

    broke_edge = False
    exit_idx, reason = min(n - 1, entry_idx + max_hold), "time"
    for j in range(entry_idx, min(n, entry_idx + max_hold + 1)):
        tm = int(t[j])
        if (long_ and float(l[j]) <= stop) or (not long_ and float(h[j]) >= stop):
            exit_idx, reason = j, "stop"
            break
        if (long_ and float(h[j]) >= tgt) or (not long_ and float(l[j]) <= tgt):
            exit_idx, reason = j, "target"
            break
        if (long_ and float(h[j]) >= hi) or (not long_ and float(l[j]) <= lo):
            broke_edge = True
        if broke_edge and trail and not np.isnan(fast[j]):
            if (long_ and c[j] < fast[j]) or (not long_ and c[j] > fast[j]):
                exit_idx, reason = j, "trail"
                break
        if tm >= FLAT_MIN:
            exit_idx, reason = j, "flat"
            break

    if reason == "stop":
        exit_px = stop
    elif reason == "target":
        exit_px = tgt
    else:
        exit_px = float(c[exit_idx])

    return {"entry_idx": entry_idx, "exit_idx": exit_idx, "reason": reason,
            "entry": entry, "exit": exit_px, "stop": stop, "risk": risk,
            "target": tgt, "long": long_, "fib50": fib50, "fib618": fib618,
            "day_hi": hi, "day_lo": lo}


def run_index(sessions: Sequence[Dict[str, Any]], zones: Sequence[Optional[Dict[str, Any]]],
              **kw: Any) -> List[Trade]:
    rows: List[Trade] = []
    for s, z in zip(sessions, zones):
        if not z:
            continue
        d = decide(s, z, **kw)
        if not d:
            continue
        ex = d["exit"]
        gross = (ex - d["entry"]) if d["long"] else (d["entry"] - ex)
        rows.append(Trade(s["day"], kw["side"], ts(s, d["entry_idx"]),
                          ts(s, d["exit_idx"]), d["entry"], ex, gross,
                          d["reason"], d["risk"], "IDX"))
    return rows


def run_futures(sessions, zones, **kw: Any) -> List[Trade]:
    rows: List[Trade] = []
    for s, z in zip(sessions, zones):
        if not z:
            continue
        d = decide(s, z, **kw)
        if not d:
            continue
        entry, ex = d["entry"], d["exit"]
        gross = (ex - entry) if d["long"] else (entry - ex)
        qty = fut_lot(s["day"])
        pnl = gross * qty - futures_cost(entry, ex, qty)
        rows.append(Trade(s["day"], kw["side"], ts(s, d["entry_idx"]),
                          ts(s, d["exit_idx"]), entry, ex, pnl, d["reason"],
                          d["risk"], "FUT", qty))
    return rows


def run_options(sessions, zones, **kw: Any) -> List[Trade]:
    rows: List[Trade] = []
    for s, z in zip(sessions, zones):
        if not z:
            continue
        d = decide(s, z, **kw)
        if not d:
            continue
        long_ = d["long"]
        kind = "CE" if long_ else "PE"
        i, j = d["entry_idx"], d["exit_idx"]
        spot = d["entry"]
        strike = round(spot / STEP) * STEP
        t_i = int(s["times"][i])
        yrs = years_left(s["dte"], float(t_i))
        prem = bs(spot, strike, yrs, kind)
        if prem <= 0:
            continue
        # option stop = BS value when the *index* sits at the stop level
        stop_prem = bs(d["stop"], strike, yrs, kind)
        stop_frac = (prem - stop_prem) / prem
        stop_frac = float(min(max(stop_frac, 0.05), 0.60))
        risk_per_lot = prem * stop_frac * LOT
        by_risk = int(RISK_BUDGET / risk_per_lot) if risk_per_lot > 0 else 0
        by_prem = int(MAX_PREMIUM / (prem * LOT)) if prem > 0 else 0
        lots = max(0, min(by_risk, by_prem))
        if lots <= 0:
            continue
        qty = LOT * lots
        t_j = int(s["times"][j])
        yrs_j = years_left(s["dte"], float(t_j))
        exit_prem = bs(d["exit"], strike, yrs_j, kind)
        pnl = (exit_prem - prem) * qty - rs.costs(prem, exit_prem, lots)
        rows.append(Trade(s["day"], kw["side"], ts(s, i), ts(s, j), prem,
                          exit_prem, pnl, d["reason"],
                          risk_per_lot * lots, "OPT", qty))
    return rows


def stats(rows: Sequence[Trade], label: str = "") -> Dict[str, Any]:
    n = len(rows)
    if not n:
        return {"label": label, "trades": 0}
    pn = [r.pnl for r in rows]
    wins = [p for p in pn if p > 0]
    losses = [p for p in pn if p <= 0]
    cum = peak = dd = 0.0
    for r in sorted(rows, key=lambda x: x.exit_ts):
        cum += r.pnl
        peak = max(peak, cum)
        dd = min(dd, cum - peak)
    gw, gl = sum(wins), -sum(losses)
    mean = sum(pn) / n
    std = (sum((p - mean) ** 2 for p in pn) / (n - 1)) ** 0.5 if n > 1 else 0.0
    reasons: Dict[str, int] = {}
    for r in rows:
        reasons[r.reason] = reasons.get(r.reason, 0) + 1
    return {
        "label": label, "trades": n,
        "win_rate": round(len(wins) / n * 100, 1),
        "net": round(sum(pn)), "pf": round(gw / gl, 2) if gl else 0.0,
        "max_dd": round(dd), "avg": round(mean),
        "avg_win": round(sum(wins) / len(wins)) if wins else 0,
        "avg_loss": round(sum(losses) / len(losses)) if losses else 0,
        "t": round(mean / (std / n ** 0.5), 2) if std else 0.0,
        "reasons": reasons,
    }


def by_year(rows: Sequence[Trade]) -> Dict[str, int]:
    out: Dict[str, int] = {}
    for r in rows:
        y = r.day[:4]
        out[y] = out.get(y, 0) + r.pnl
    return {k: round(v) for k, v in out.items()}


def trades_by_year(rows: Sequence[Trade]) -> Dict[str, int]:
    out: Dict[str, int] = {}
    for r in rows:
        out[r.day[:4]] = out.get(r.day[:4], 0) + 1
    return out


def split(rows: Sequence[Trade]) -> Tuple[List[Trade], List[Trade]]:
    train = [r for r in rows if date.fromisoformat(r.day) <= TRAIN_END]
    test = [r for r in rows if date.fromisoformat(r.day) > TRAIN_END]
    return train, test


VARIANTS = {
    "AS-DESCRIBED (short, ribbon+RSI, SL 61.8%, target DAY LOW)":
        dict(first_bars=6, side="short", confirm="ribbon_rsi", stop_buffer=0.0,
             target="dayedge", rr=0.0, trail=False, max_hold=75),
    "GRID BEST (short, SL +0.15 leg, measured move)":
        dict(first_bars=6, side="short", confirm="ribbon_rsi", stop_buffer=0.15,
             target="measured", rr=0.0, trail=True, max_hold=75),
    "GRID 2 (long, no ribbon/RSI, stop +0.15 leg, 2R)":
        dict(first_bars=6, side="long", confirm="none", stop_buffer=0.15,
             target="rr", rr=2.0, trail=True, max_hold=75),
    "GRID 3 (long, ribbon+RSI, stop +0.15 leg, 2R)":
        dict(first_bars=6, side="long", confirm="ribbon_rsi", stop_buffer=0.15,
             target="rr", rr=2.0, trail=True, max_hold=75),
}


def main() -> int:
    frame = rs.load_frame()
    sessions = build_sessions(frame)
    print(f"sessions={len(sessions)}  {sessions[0]['day']} .. {sessions[-1]['day']}")
    print("DATA: 5-minute NIFTY spot index only -> 5m analogue of the 1m idea.\n")

    zones = {fb: [zone(s, fb, 0.5) for s in sessions] for fb in (6, 12)}
    n_zone = {fb: sum(z is not None for z in zz) for fb, zz in zones.items()}
    print(f"sessions with a valid opening-impulse zone: fb6={n_zone[6]} "
          f"fb12={n_zone[12]} of {len(sessions)}\n")

    # ---- stage 1: index-level grid (raw edge in points) -------------------
    grid: List[Dict[str, Any]] = []
    for fb in (6, 12):
        zz = zones[fb]
        for side in ("short", "long"):
            for confirm in ("none", "ema", "ribbon_rsi"):
                for buf in (0.0, 0.15):
                    for target, rr in (("dayedge", 0.0), ("opposite", 0.0),
                                       ("measured", 0.0), ("rr", 1.0),
                                       ("rr", 2.0)):
                        kw = dict(side=side, confirm=confirm, stop_buffer=buf,
                                  target=target, rr=rr,
                                  trail=(target != "dayedge"), max_hold=75)
                        rows = run_index(sessions, zz, **kw)
                        st = stats(rows)
                        if not st.get("trades"):
                            continue
                        grid.append({"first_bars": fb, **kw, **st})
    grid.sort(key=lambda g: g["avg"], reverse=True)
    print("TOP 10 GRID CELLS (index points, no costs, full sample)")
    for g in grid[:10]:
        print(f"  fb={g['first_bars']:>2} {g['side']:<5} {g['confirm']:<10} "
              f"buf={g['stop_buffer']:<4} tgt={g['target']:<9} rr={g['rr']:<3} "
              f"n={g['trades']:>4} win={g['win_rate']:>5.1f}% avg={g['avg']:>6.1f}pt "
              f"PF={g['pf']:>5.2f} t={g['t']:>6.2f}")
    print(f"\ncells with positive mean points: "
          f"{sum(1 for g in grid if g['avg'] > 0)}/{len(grid)}\n")

    # ---- stage 2: named variants, three vehicles --------------------------
    report: Dict[str, Any] = {"data_note": "5m analogue; no 1m NIFTY data in repo",
                              "zone_sessions": n_zone, "grid": grid,
                              "variants": {}}
    for name, kw in VARIANTS.items():
        fb = kw.pop("first_bars")
        zz = zones[fb]
        per_vehicle: Dict[str, Any] = {}
        for veh, fn in (("IDX", run_index), ("FUT", run_futures),
                        ("OPT", run_options)):
            rows = fn(sessions, zz, **kw)
            tr, te = split(rows)
            ex = [r for r in rows if r.day[:4] != "2020"]
            per_vehicle[veh] = {"full": stats(rows, veh),
                                "ex2020": stats(ex, "ex2020"),
                                "train": stats(tr, "train"),
                                "test": stats(te, "test"),
                                "yearly": by_year(rows)}
        per_vehicle["counts"] = trades_by_year(
            run_options(sessions, zz, **kw))
        report["variants"][name] = per_vehicle
        print(name)
        for veh in ("IDX", "FUT", "OPT"):
            f = per_vehicle[veh]["full"]
            t_ = per_vehicle[veh]["test"]
            e = per_vehicle[veh]["ex2020"]
            if not f.get("trades"):
                print(f"  {veh:<4} no trades")
                continue
            print(f"  {veh:<4} n={f['trades']:>4} win={f['win_rate']:>5.1f}% "
                  f"net={f['net']:>11,} PF={f['pf']:>5.2f} "
                  f"DD={f['max_dd']:>11,} avg={f['avg']:>8,} t={f['t']:>6.2f} "
                  f"| test n={t_.get('trades', 0)} net={t_.get('net', 0):>9,} "
                  f"PF={t_.get('pf', 0)}"
                  f" | ex2020 n={e.get('trades', 0)} net={e.get('net', 0):>9,} "
                  f"PF={e.get('pf', 0)}")
        print(f"  yearly OPT: {per_vehicle['OPT']['yearly']}")
        print(f"  counts    : {per_vehicle['counts']}")
        print(f"  reasons   : {per_vehicle['OPT']['full'].get('reasons')}\n")

    # ---- stage 3: parameter sensitivity on the two candidates -------------
    print("SENSITIVITY (index-level, full sample) - does the edge survive?")
    knobs = {
        "GRID BEST short measured": dict(side="short", confirm="ribbon_rsi",
                                         stop_buffer=0.15, target="measured",
                                         rr=0.0, trail=True, max_hold=75),
        "GRID 2 long none 2R": dict(side="long", confirm="none",
                                    stop_buffer=0.15, target="rr", rr=2.0,
                                    trail=True, max_hold=75),
    }
    sens: Dict[str, Any] = {}
    for label, kw in knobs.items():
        cells = []
        for fb in (6, 9, 12):
            for ml in (0.0, 0.25, 0.5, 1.0):
                zz = [zone(s, fb, ml) for s in sessions]
                st = stats(run_index(sessions, zz, **kw), f"fb{fb}_ml{ml}")
                cells.append({"first_bars": fb, "min_leg_atr": ml, **st})
        sens[label] = cells
        pos = sum(1 for c in cells if c.get("avg", 0) > 0)
        print(f"  {label}: {pos}/{len(cells)} cells positive; "
              f"avg range {min(c['avg'] for c in cells)}.."
              f"{max(c['avg'] for c in cells)} pts")
        for c in cells:
            print(f"    fb={c['first_bars']:>2} min_leg={c['min_leg_atr']:<4} "
                  f"n={c.get('trades', 0):>4} win={c.get('win_rate', 0):>5.1f}% "
                  f"avg={c.get('avg', 0):>6.1f}pt PF={c.get('pf', 0):>5.2f}")
    report["sensitivity"] = sens


    path = ROOT / "output" / "fib_golden_zone_results_20261204.json"
    path.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    print(f"Saved: {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
