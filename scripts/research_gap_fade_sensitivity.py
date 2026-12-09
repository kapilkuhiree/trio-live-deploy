"""Research-only: sensitivity of the gap-fade result to IV and cost assumptions."""

from __future__ import annotations

import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import research_own_strategy as rs  # noqa: E402

CFG = [
    ("GAP 0.3% s20 t30 h30", 0.3, 0.20, 0.30, 30),
    ("GAP 0.4% s20 t30 h30", 0.4, 0.20, 0.30, 30),
    ("GAP 0.5% s20 t25 h12", 0.5, 0.20, 0.25, 12),
]

rs.SESSIONS = rs.build_sessions(rs.load_frame())
ORIG_COSTS = rs.costs


def one_lot(trades):
    rows = []
    for t in trades:
        gross = (t["exit_prem"] - t["entry_prem"]) * rs.LOT
        cost = rs.costs(t["entry_prem"], t["exit_prem"], 1)
        rows.append({"ts": t["exit_ts"], "pnl": gross - cost})
    wins = [r["pnl"] for r in rows if r["pnl"] > 0]
    losses = [r["pnl"] for r in rows if r["pnl"] <= 0]
    cum = peak = dd = 0.0
    for r in sorted(rows, key=lambda x: x["ts"]):
        cum += r["pnl"]
        peak = max(peak, cum)
        dd = min(dd, cum - peak)
    gw, gl = sum(wins), -sum(losses)
    net = sum(r["pnl"] for r in rows)
    return (len(rows), len(wins) / len(rows) * 100 if rows else 0,
            net, gw / gl if gl else float("inf"), dd)


def run_case(label, iv, cost_mult):
    rs.IV = iv

    def scaled(entry, exit_, lots):
        return ORIG_COSTS(entry, exit_, lots) * cost_mult

    rs.costs = scaled
    out = []
    for name, gap, stop, target, hold in CFG:
        trades = rs.simulate(
            rs.SESSIONS, rs.signals_gap,
            {"gap_pct": gap, "entry_min": 30, "confirm": True},
            stop_frac=stop, target_frac=target, max_hold=hold, label=name)
        tr, te = rs.split(trades, rs.TRAIN_END)
        n, wr, net, pf, dd = one_lot(trades)
        n2, wr2, net2, pf2, dd2 = one_lot(te)
        out.append((name, n, wr, net, pf, dd, n2, wr2, net2, pf2, dd2))
    print(f"\n{label} (IV={iv}, costs x{cost_mult})")
    print(f"{'Strategy':<24}{'n':>4}{'win%':>7}{'net':>10}{'PF':>6}{'DD':>10}"
          f"{' | test n':>9}{'win%':>7}{'net':>9}{'PF':>6}{'DD':>9}")
    for row in out:
        name, n, wr, net, pf, dd, n2, wr2, net2, pf2, dd2 = row
        print(f"{name:<24}{n:>4}{wr:>7.1f}{net:>10,.0f}{pf:>6.2f}{dd:>10,.0f}"
              f"{n2:>9}{wr2:>7.1f}{net2:>9,.0f}{pf2:>6.2f}{dd2:>9,.0f}")


for label, iv, cm in (("BASE", 0.14, 1.0), ("IV 18%", 0.18, 1.0),
                      ("IV 22%", 0.22, 1.0), ("2x costs", 0.14, 2.0),
                      ("IV 18% + 2x costs", 0.18, 2.0)):
    run_case(label, iv, cm)
