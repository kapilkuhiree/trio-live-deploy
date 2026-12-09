"""ORB + SMT: monthly correlation and combined-book behaviour.

Both books use the same 5m NIFTY data, costs and option model:
  ORB  = paper rules, 1 entry/day, premium stop 25% / target 35%, 12-bar hold
  SMT  = trap + extreme OB, structural stop/target, 1 entry/day, 12-bar hold

The "combined" book simply adds the two sleeves' daily P&L (each already
risk-sized). It is a research view of sleeve diversification, not a single
margin/risk-limit portfolio.

Usage: python scripts/research_smt_orb_combo.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Dict, List

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import research_own_strategy as rs  # noqa: E402
import research_nifty_opt_vs_fut as of  # noqa: E402
import research_smc_rules as smc  # noqa: E402
from research_fib_golden_zone2 import build_sessions, stats  # noqa: E402
import research_smt_vs_orb as cmp  # noqa: E402


def daily(rows) -> Dict[str, float]:
    out: Dict[str, float] = {}
    for r in rows:
        out[r.day] = out.get(r.day, 0.0) + r.pnl
    return out


def equity(d: Dict[str, float]) -> Dict[str, float]:
    cum = 0.0
    out = {}
    for k in sorted(d):
        cum += d[k]
        out[k] = cum
    return out


def dd_of(d: Dict[str, float]) -> float:
    cum = peak = 0.0
    dd = 0.0
    for k in sorted(d):
        cum += d[k]
        peak = max(peak, cum)
        dd = min(dd, cum - peak)
    return dd


def main() -> int:
    frame = rs.load_frame()
    sessions = build_sessions(frame)
    analyzed = [smc.analyze(s, k=2) for s in sessions]

    orb_sig = {s["day"]: rs.signals_orb(s, {"confirm": 2}) for s in sessions}
    smt_plans = [smc.plan_smc(a, zone_kind="ob", require_two=True, min_rr=1.0)
                 for a in analyzed]

    orb_rows = cmp.run_sig(sessions, orb_sig, "OPT", 1)
    smt_rows = smc.run_vehicle(sessions, smt_plans, "OPT", max_hold=12)

    o, s = daily(orb_rows), daily(smt_rows)
    days = sorted(set(o) | set(s))
    combo = {d: o.get(d, 0.0) + s.get(d, 0.0) for d in days}

    months = sorted({d[:7] for d in days})
    mo = {m: sum(v for d, v in o.items() if d[:7] == m) for m in months}
    ms = {m: sum(v for d, v in s.items() if d[:7] == m) for m in months}
    mc = {m: mo[m] + ms[m] for m in months}

    import statistics as st
    xs, ys = list(mo.values()), list(ms.values())
    mx, my = st.mean(xs), st.mean(ys)
    cov = sum((a - mx) * (b - my) for a, b in zip(xs, ys))
    corr = cov / ((sum((a - mx) ** 2 for a in xs) *
                   sum((b - my) ** 2 for b in ys)) ** 0.5)

    def year(d: Dict[str, float]) -> Dict[str, float]:
        out: Dict[str, float] = {}
        for k, v in d.items():
            out[k[:4]] = out.get(k[:4], 0.0) + v
        return {k: round(v) for k, v in sorted(out.items())}

    report = {
        "orb": {"daily_net": round(sum(o.values())), "dd": round(dd_of(o)),
                "best_day": round(max(o.values())), "worst_day": round(min(o.values())),
                "yearly": year(o)},
        "smt": {"daily_net": round(sum(s.values())), "dd": round(dd_of(s)),
                "best_day": round(max(s.values())), "worst_day": round(min(s.values())),
                "yearly": year(s)},
        "combo": {"daily_net": round(sum(combo.values())), "dd": round(dd_of(combo)),
                  "yearly": year(combo)},
        "monthly_corr": round(corr, 3),
        "months_positive": {
            "orb": sum(1 for v in mo.values() if v > 0),
            "smt": sum(1 for v in ms.values() if v > 0),
            "combo": sum(1 for v in mc.values() if v > 0),
            "n": len(months)},
        "monthly": {m: {"orb": round(mo[m]), "smt": round(ms[m]),
                        "combo": round(mc[m])} for m in months},
    }
    print(f"ORB  net={report['orb']['daily_net']:>10,} DD={report['orb']['dd']:>10,}")
    print(f"SMT  net={report['smt']['daily_net']:>10,} DD={report['smt']['dd']:>10,}")
    print(f"COMBO net={report['combo']['daily_net']:>9,} DD={report['combo']['dd']:>10,}")
    print(f"monthly correlation = {corr:.3f}")
    print(f"positive months: {report['months_positive']}")
    print(f"ORB yearly  {report['orb']['yearly']}")
    print(f"SMT yearly  {report['smt']['yearly']}")
    print(f"COMBO yearly{report['combo']['yearly']}")

    path = ROOT / "output" / "smt_orb_combo_20261205.json"
    path.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    print(f"Saved: {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
