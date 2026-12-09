"""Research-only: does the opening-gap fade add value on top of ORB?

Both strategies are simulated inside ONE session loop sharing the live book's
constraints:

* max 2 option entries per day, total, across both strategies
* the gap-fade signal is considered first (it fires at 09:45-09:50)
* 300s cooldown after a losing exit, no re-entry limit beyond the daily cap
* everything flat by 15:10

That answers the real question -  "does this improve the book I already run" -
rather than comparing two standalone equity curves that could never both be
traded at full size.

Usage:
    python scripts/research_gap_orb_combo.py
"""

from __future__ import annotations

import json
import sys
from collections import defaultdict
from datetime import date
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import research_own_strategy as rs  # noqa: E402

GAP_CFG = {"gap_pct": 0.4, "entry_min": 30, "confirm": True}
GAP_KW = dict(stop_frac=0.20, target_frac=0.30, max_hold=30)
ORB_CFG = {"confirm": 2}
ORB_KW = dict(stop_frac=0.25, target_frac=0.35, max_hold=12)


def simulate_combo(
    sessions: Sequence[Dict[str, Any]],
    legs: Sequence[Tuple[str, Any, Dict[str, Any], Dict[str, Any]]],
    max_daily: int,
    cooldown: int = 300,
    per_strategy_cap: Optional[Dict[str, int]] = None,
) -> List[Dict[str, Any]]:
    """legs: (label, signal_fn, params, kwargs) in priority order."""
    caps = per_strategy_cap or {}
    trades: List[Dict[str, Any]] = []
    for sess in sessions:
        sigs = []
        for label, fn, params, kw in legs:
            for idx, kind in fn(sess, params).items():
                sigs.append((idx, kind, label, kw))
        if not sigs:
            continue
        by_idx: Dict[int, List[Tuple[str, Dict[str, Any]]]] = defaultdict(list)
        for idx, kind, label, kw in sigs:
            by_idx[idx].append((kind, label, kw))

        c, o, times = sess["close"], sess["open"], sess["times"]
        dte, n = sess["dte"], len(c)
        open_trade: Optional[Dict[str, Any]] = None
        entries = 0
        used: Dict[str, int] = defaultdict(int)
        last_exit_min: Optional[int] = None
        last_pnl = 0.0

        for i in range(n):
            t = int(times[i])
            if open_trade is not None:
                exit_prem = rs.option_price(c[i], open_trade["strike"],
                                            open_trade["kind"], dte)
                reason = None
                if exit_prem <= open_trade["stop_prem"]:
                    reason = "stop"
                elif exit_prem >= open_trade["target_prem"]:
                    reason = "target"
                elif i - open_trade["entry_idx"] >= open_trade["max_hold"]:
                    reason = "time"
                elif t >= rs.FLAT_MIN:
                    reason = "flat"
                if reason:
                    qty = rs.LOT * open_trade["lots"]
                    gross = (exit_prem - open_trade["entry_prem"]) * qty
                    cost = rs.costs(open_trade["entry_prem"], exit_prem,
                                    open_trade["lots"])
                    pnl = gross - cost
                    trades.append({
                        "day": open_trade["day"], "kind": open_trade["kind"],
                        "strategy": open_trade["strategy"],
                        "strike": open_trade["strike"],
                        "lots": open_trade["lots"],
                        "entry_ts": open_trade["entry_ts"],
                        "exit_ts": f"{sess['day']}T{t // 60 + 9:02d}:{t % 60:02d}",
                        "entry_prem": open_trade["entry_prem"],
                        "exit_prem": round(exit_prem, 2),
                        "gross_pnl": round(gross, 2),
                        "costs": round(cost, 2),
                        "pnl": round(pnl, 2),
                        "reason": reason,
                    })
                    last_exit_min, last_pnl = t, pnl
                    open_trade = None
                continue

            if t < rs.GATE_MIN or t > rs.CUTOFF_MIN or entries >= max_daily:
                continue
            here = by_idx.get(i)
            if not here:
                continue
            if i + 1 >= n:
                continue
            if last_exit_min is not None and last_pnl < 0 \
                    and (times[i + 1] - last_exit_min) * 60 < cooldown:
                continue
            pick = None
            for cand in here:
                if cand[1] in caps and used[cand[1]] >= caps[cand[1]]:
                    continue
                pick = cand
                break
            if pick is None:
                continue
            kind, label, kw = pick
            spot = float(o[i + 1])
            if spot <= 0:
                continue
            strike = round(spot / rs.STEP) * rs.STEP
            prem = rs.option_price(spot, strike, kind, dte)
            lots = rs.lots_for(prem, kw["stop_frac"])
            if prem <= 0 or lots <= 0:
                continue
            open_trade = {
                "day": sess["day"], "kind": kind, "strategy": label,
                "strike": strike, "lots": lots,
                "entry_prem": round(prem, 2),
                "stop_prem": prem * (1 - kw["stop_frac"]),
                "target_prem": prem * (1 + kw["target_frac"]),
                "max_hold": kw["max_hold"],
                "entry_idx": i + 1,
                "entry_ts": f"{sess['day']}T{int(times[i + 1]) // 60 + 9:02d}:"
                            f"{int(times[i + 1]) % 60:02d}",
            }
            entries += 1
            used[label] += 1
        if open_trade is not None:
            i = n - 1
            exit_prem = rs.option_price(c[i], open_trade["strike"],
                                        open_trade["kind"], dte)
            qty = rs.LOT * open_trade["lots"]
            gross = (exit_prem - open_trade["entry_prem"]) * qty
            cost = rs.costs(open_trade["entry_prem"], exit_prem,
                            open_trade["lots"])
            trades.append({
                "day": open_trade["day"], "kind": open_trade["kind"],
                "strategy": open_trade["strategy"], "strike": open_trade["strike"],
                "lots": open_trade["lots"], "entry_ts": open_trade["entry_ts"],
                "exit_ts": f"{sess['day']}T{int(times[-1]) // 60 + 9:02d}:"
                           f"{int(times[-1]) % 60:02d}",
                "entry_prem": open_trade["entry_prem"],
                "exit_prem": round(exit_prem, 2),
                "gross_pnl": round(gross, 2),
                "costs": round(cost, 2),
                "pnl": round(gross - cost, 2),
                "reason": "eod",
            })
    return trades


def line(s: Dict[str, Any]) -> str:
    pf = "inf" if s["profit_factor"] == float("inf") else f"{s['profit_factor']:.2f}"
    return (f"{s['trades']:>5}{s['win_rate']:>7.1f}%{s['net']:>12,.0f}"
            f"{pf:>7}{s['max_dd']:>12,.0f}{s['avg']:>9,.0f}{s['t_stat']:>7.2f}")


def by_strategy(trades: Sequence[Dict[str, Any]]) -> Dict[str, Dict[str, float]]:
    out: Dict[str, Dict[str, float]] = defaultdict(lambda: {"n": 0, "net": 0.0})
    for t in trades:
        out[t["strategy"]]["n"] += 1
        out[t["strategy"]]["net"] += t["pnl"]
    return out


def main() -> int:
    rs.SESSIONS = rs.build_sessions(rs.load_frame())
    sessions = rs.SESSIONS
    print(f"sessions={len(sessions)}  {sessions[0]['day']} .. {sessions[-1]['day']}")

    cases = [
        ("ORB only", [("ORB", rs.signals_orb, ORB_CFG, ORB_KW)], {}, 2),
        ("GAP only", [("GAP", rs.signals_gap, GAP_CFG, GAP_KW)], {}, 2),
        ("ORB + GAP (shared pool, cap 2)",
         [("GAP", rs.signals_gap, GAP_CFG, GAP_KW),
          ("ORB", rs.signals_orb, ORB_CFG, ORB_KW)], {}, 2),
        ("ORB<=2 + GAP<=1 (dedicated sleeve)",
         [("GAP", rs.signals_gap, GAP_CFG, GAP_KW),
          ("ORB", rs.signals_orb, ORB_CFG, ORB_KW)],
         {"GAP": 1, "ORB": 2}, 3),
        ("ORB<=2 + GAP<=2 (dedicated sleeve)",
         [("GAP", rs.signals_gap, GAP_CFG, GAP_KW),
          ("ORB", rs.signals_orb, ORB_CFG, ORB_KW)],
         {"GAP": 2, "ORB": 2}, 4),
        ("ORB cap 3 (raise cap, no GAP)",
         [("ORB", rs.signals_orb, ORB_CFG, ORB_KW)], {}, 3),
    ]

    header = (f"{'Book':<36}{'n':>5}{'win%':>8}{'net':>12}{'PF':>7}"
              f"{'MaxDD':>12}{'avg':>9}{'t':>7}")
    rows = []
    print("\nFULL SAMPLE 2019-2026")
    print(header)
    print("-" * len(header))
    for label, legs, caps, cap in cases:
        trades = simulate_combo(sessions, legs, max_daily=cap,
                                per_strategy_cap=caps)
        full = rs.stats(trades, label)
        tr, te = rs.split(trades, rs.TRAIN_END)
        rows.append({"label": label, "cap": cap, "per_strategy_cap": caps,
                     "full": full,
                     "train": rs.stats(tr, label), "test": rs.stats(te, label),
                     "trades": trades})
        print(f"{label:<36}{line(full)}")

    print("\nTRAIN 2019-2024")
    print(header)
    print("-" * len(header))
    for r in rows:
        print(f"{r['label']:<36}{line(r['train'])}")

    print("\nTEST 2025-2026")
    print(header)
    print("-" * len(header))
    for r in rows:
        print(f"{r['label']:<36}{line(r['test'])}")

    print("\nATTRIBUTION (full sample)")
    for r in rows:
        parts = ", ".join(f"{k}: n={int(v['n'])} net={v['net']:,.0f}"
                          for k, v in sorted(by_strategy(r["trades"]).items()))
        print(f"{r['label']:<36}{parts}")

    print("\nYEARLY NET")
    years = sorted({t["day"][:4] for r in rows for t in r["trades"]})
    print(f"{'Book':<36}" + "".join(f"{y:>10}" for y in years))
    for r in rows:
        y = defaultdict(float)
        for t in r["trades"]:
            y[t["day"][:4]] += t["pnl"]
        print(f"{r['label']:<36}" + "".join(f"{y.get(k, 0):>10,.0f}" for k in years))

    print("\nDAILY-P&L CORRELATION (ORB vs GAP, days both trade)")
    orb = {t["day"]: 0.0 for t in rows[0]["trades"]}
    for t in rows[0]["trades"]:
        orb[t["day"]] += t["pnl"]
    gap = {t["day"]: 0.0 for t in rows[1]["trades"]}
    for t in rows[1]["trades"]:
        gap[t["day"]] += t["pnl"]
    both = sorted(set(orb) & set(gap))
    if len(both) > 2:
        xs = [orb[d] for d in both]
        ys = [gap[d] for d in both]
        mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
        cov = sum((a - mx) * (b - my) for a, b in zip(xs, ys))
        vx = sum((a - mx) ** 2 for a in xs) ** 0.5
        vy = sum((b - my) ** 2 for b in ys) ** 0.5
        print(f"overlap days={len(both)}  corr={cov / (vx * vy):.3f}" if vx and vy
              else f"overlap days={len(both)} (no variance)")
    print(f"days ORB traded={len(orb)}  days GAP traded={len(gap)}  "
          f"overlap={len(both)}")

    payload = [{k: v for k, v in r.items() if k != "trades"} for r in rows]
    payload.append({"overlap_days": len(both)})
    out = ROOT / "output" / "gap_orb_combo_20261204.json"
    out.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
    print(f"\nSaved: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
