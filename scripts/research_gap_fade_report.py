"""Research-only: final validation of the opening-gap-fade strategy vs ORB.

Uses the same data, pricing, sizing, costs and exit convention for every row so
the comparison is apples to apples.  Reports train (2019-2024), test (2025-2026)
and full-sample numbers, plus yearly nets, long/short split and drawdown in R.

Usage:
    python scripts/research_gap_fade_report.py
"""

from __future__ import annotations

import json
import sys
from collections import defaultdict
from datetime import date
from pathlib import Path
from typing import Any, Dict, List, Sequence

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import research_own_strategy as rs  # noqa: E402

RISK = rs.RISK_BUDGET          # Rs per trade of modelled max loss


def run(label: str, fn, params: Dict[str, Any], **kw) -> Dict[str, Any]:
    kw = dict(kw)
    kw["label"] = label
    trades = rs.simulate(rs.SESSIONS, fn, params, **kw)
    tr, te = rs.split(trades, rs.TRAIN_END)
    return {
        "label": label,
        "params": params,
        "kwargs": {k: v for k, v in kw.items() if k != "label"},
        "train": rs.stats(tr, label),
        "test": rs.stats(te, label),
        "full": rs.stats(trades, label),
        "trades": trades,
    }


def extras(trades: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    by_year: Dict[str, float] = defaultdict(float)
    by_kind: Dict[str, Dict[str, float]] = defaultdict(lambda: {"n": 0, "net": 0.0})
    by_reason: Dict[str, int] = defaultdict(int)
    wins = [t["pnl"] for t in trades if t["pnl"] > 0]
    losses = [t["pnl"] for t in trades if t["pnl"] <= 0]
    for t in trades:
        by_year[t["day"][:4]] += t["pnl"]
        k = by_kind[t["kind"]]
        k["n"] += 1
        k["net"] += t["pnl"]
        by_reason[t["reason"]] += 1
    months = defaultdict(float)
    for t in trades:
        months[t["day"][:7]] += t["pnl"]
    return {
        "by_year": {k: round(v) for k, v in sorted(by_year.items())},
        "by_kind": {k: {"n": int(v["n"]), "net": round(v["net"])}
                    for k, v in sorted(by_kind.items())},
        "by_reason": dict(sorted(by_reason.items())),
        "avg_win": round(sum(wins) / len(wins)) if wins else 0,
        "avg_loss": round(sum(losses) / len(losses)) if losses else 0,
        "expectancy_R": round((sum(t["pnl"] for t in trades) / len(trades))
                              / RISK, 3) if trades else 0,
        "positive_months": sum(1 for v in months.values() if v > 0),
        "months": len(months),
        "dd_in_R": round(-rs.stats(trades, "x")["max_dd"] / RISK, 1),
    }


def line(s: Dict[str, Any]) -> str:
    pf = "inf" if s["profit_factor"] == float("inf") else f"{s['profit_factor']:.2f}"
    return (f"{s['trades']:>5}{s['win_rate']:>7.1f}%{s['net']:>12,.0f}"
            f"{pf:>7}{s['max_dd']:>12,.0f}{s['avg']:>9,.0f}{s['t_stat']:>7.2f}")


def stats_one_lot(trades: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """P&L if every signal is traded with exactly one 65-lot (no scaling)."""
    rows = []
    for t in trades:
        gross = (t["exit_prem"] - t["entry_prem"]) * rs.LOT
        cost = rs.costs(t["entry_prem"], t["exit_prem"], 1)
        rows.append({"exit_ts": t["exit_ts"], "pnl": gross - cost})
    if not rows:
        return {"trades": 0, "net": 0.0, "win_rate": 0.0,
                "profit_factor": 0.0, "max_dd": 0.0, "avg": 0.0}
    wins = [r["pnl"] for r in rows if r["pnl"] > 0]
    losses = [r["pnl"] for r in rows if r["pnl"] <= 0]
    cum = peak = dd = 0.0
    for r in sorted(rows, key=lambda x: x["exit_ts"]):
        cum += r["pnl"]
        peak = max(peak, cum)
        dd = min(dd, cum - peak)
    net = sum(r["pnl"] for r in rows)
    gw, gl = sum(wins), -sum(losses)
    return {
        "trades": len(rows), "net": round(net),
        "win_rate": round(len(wins) / len(rows) * 100, 1),
        "profit_factor": round(gw / gl, 2) if gl else float("inf"),
        "max_dd": round(dd), "avg": round(net / len(rows)),
    }


def main() -> int:
    rs.SESSIONS = rs.build_sessions(rs.load_frame())
    sessions = rs.SESSIONS
    print(f"sessions={len(sessions)}  {sessions[0]['day']} .. {sessions[-1]['day']}")

    runs: List[Dict[str, Any]] = []
    for gap in (0.3, 0.4, 0.5):
        runs.append(run(
            f"GAP {gap}% stop20 tgt25 hold12",
            rs.signals_gap,
            {"gap_pct": gap, "entry_min": 30, "confirm": True},
            stop_frac=0.20, target_frac=0.25, max_hold=12))
        runs.append(run(
            f"GAP {gap}% stop20 tgt30 hold30",
            rs.signals_gap,
            {"gap_pct": gap, "entry_min": 30, "confirm": True},
            stop_frac=0.20, target_frac=0.30, max_hold=30))
    runs.append(run(
        "GAP 0.4% stop30 tgt15 hold24 (high win)",
        rs.signals_gap, {"gap_pct": 0.4, "entry_min": 30, "confirm": True},
        stop_frac=0.30, target_frac=0.15, max_hold=24))
    runs.append(run(
        "GAP 0.4% no-confirm stop20 tgt25 hold12",
        rs.signals_gap, {"gap_pct": 0.4, "entry_min": 30, "confirm": False},
        stop_frac=0.20, target_frac=0.25, max_hold=12))
    for gap in (0.3, 0.4):
        for stop, target, hold in ((0.25, 0.20, 24), (0.30, 0.20, 24),
                                   (0.25, 0.25, 24)):
            runs.append(run(
                f"GAP {gap}% stop{int(stop*100)} tgt{int(target*100)} hold{hold}",
                rs.signals_gap,
                {"gap_pct": gap, "entry_min": 30, "confirm": True},
                stop_frac=stop, target_frac=target, max_hold=hold))
    runs.append(run(
        "ORB baseline stop25 tgt35 hold12",
        rs.signals_orb, {"confirm": 2},
        stop_frac=0.25, target_frac=0.35, max_hold=12))
    runs.append(run(
        "ORB baseline stop20 tgt30 hold12",
        rs.signals_orb, {"confirm": 2},
        stop_frac=0.20, target_frac=0.30, max_hold=12))

    header = (f"{'Strategy':<38}{'n':>5}{'win%':>8}{'net':>12}{'PF':>7}"
              f"{'MaxDD':>12}{'avg':>9}{'t':>7}")
    print("\n" + header)
    print("-" * len(header))
    for r in runs:
        print(f"{r['label']:<38}{line(r['full'])}")

    print("\nTRAIN 2019-2024")
    print(header)
    print("-" * len(header))
    for r in runs:
        print(f"{r['label']:<38}{line(r['train'])}")

    print("\nTEST 2025-2026 (out of sample)")
    print(header)
    print("-" * len(header))
    for r in runs:
        print(f"{r['label']:<38}{line(r['test'])}")

    payload = []
    for r in runs:
        payload.append({
            "label": r["label"], "params": r["params"], "kwargs": r["kwargs"],
            "train": r["train"], "test": r["test"], "full": r["full"],
            **extras(r["trades"]),
        })

    print("\nYEARLY NET (Rs)")
    years = sorted({y for p in payload for y in p["by_year"]})
    print(f"{'Strategy':<38}" + "".join(f"{y:>9}" for y in years))
    for p in payload:
        print(f"{p['label']:<38}" + "".join(f"{p['by_year'].get(y, 0):>9,}" for y in years))

    print("\nSIDE SPLIT (full sample)")
    for p in payload:
        sides = ", ".join(f"{k}: n={v['n']} net={v['net']:,}"
                          for k, v in p["by_kind"].items())
        print(f"{p['label']:<38}{sides}")

    print("\nRISK PROFILE (full sample, risk/trade Rs 7,000)")
    print(f"{'Strategy':<38}{'avgWin':>9}{'avgLoss':>9}{'exp R':>8}"
          f"{'DD R':>7}{'+months':>10}")
    for p in payload:
        print(f"{p['label']:<38}{p['avg_win']:>9,}{p['avg_loss']:>9,}"
              f"{p['expectancy_R']:>8.3f}{p['dd_in_R']:>7.1f}"
              f"{str(p['positive_months']) + '/' + str(p['months']):>10}")

    print("\n1-LOT VIEW (65 qty, full sample, no scaling)")
    print(f"{'Strategy':<38}{'n':>5}{'win%':>8}{'net':>11}{'PF':>7}"
          f"{'MaxDD':>11}{'avg':>8}")
    for r, p in zip(runs, payload):
        s = stats_one_lot(r["trades"])
        p["one_lot"] = s
        pf = "inf" if s["profit_factor"] == float("inf") else f"{s['profit_factor']:.2f}"
        print(f"{r['label']:<38}{s['trades']:>5}{s['win_rate']:>7.1f}%"
              f"{s['net']:>11,}{pf:>7}{s['max_dd']:>11,}{s['avg']:>8,}")

    print("\n1-LOT TEST 2025-2026")
    print(f"{'Strategy':<38}{'n':>5}{'win%':>8}{'net':>11}{'PF':>7}"
          f"{'MaxDD':>11}{'avg':>8}")
    for r, p in zip(runs, payload):
        te = [t for t in r["trades"] if date.fromisoformat(t["day"]) > rs.TRAIN_END]
        s = stats_one_lot(te)
        p["one_lot_test"] = s
        pf = "inf" if s["profit_factor"] == float("inf") else f"{s['profit_factor']:.2f}"
        print(f"{r['label']:<38}{s['trades']:>5}{s['win_rate']:>7.1f}%"
              f"{s['net']:>11,}{pf:>7}{s['max_dd']:>11,}{s['avg']:>8,}")

    out = ROOT / "output" / "gap_fade_validation_20261204.json"
    out.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
    print(f"\nSaved: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
