"""Sensitivity checks for the SMC/ICT SNF rules backtest.

- holding period (6/12/24/48/75 bars) for the three best families
- IV sensitivity (10%-28%) for the option leg
- futures slippage sensitivity
- directional split (long vs short) to see whether one side carries everything

Usage: python scripts/research_smc_sensitivity.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Sequence

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import research_own_strategy as rs  # noqa: E402
import research_nifty_opt_vs_fut as of  # noqa: E402
from research_fib_golden_zone2 import (  # noqa: E402
    build_sessions, split, stats, ts,
)
import research_smc_rules as smc  # noqa: E402


def dte_buckets(rows: Sequence[smc.Trade], sessions) -> Dict[str, Any]:
    by_day = {s["day"]: s["dte"] for s in sessions}
    out: Dict[str, List[smc.Trade]] = {}
    for r in rows:
        d = by_day.get(r.day, 3.0)
        k = "<=1" if d <= 1 else ("1-2" if d <= 2 else ("2-3" if d <= 3 else ">3"))
        out.setdefault(k, []).append(r)
    return {k: stats(v) for k, v in sorted(out.items())}


def main() -> int:
    frame = rs.load_frame()
    sessions = build_sessions(frame)
    analyzed = [smc.analyze(s, k=2) for s in sessions]

    families = {
        "SMT trap + extreme OB": lambda a: smc.plan_smc(
            a, zone_kind="ob", require_two=True, min_rr=1.0),
        "OB sweep (2R min)": lambda a: smc.plan_smc(
            a, zone_kind="ob", require_two=False, min_rr=2.0),
        "AMD power-of-3": lambda a: smc.plan_amd(a),
    }
    report: Dict[str, Any] = {}

    for name, fn in families.items():
        plans = [fn(a) for a in analyzed]
        hold = {}
        for bars in (6, 12, 24, 48, 75):
            s_idx = stats(smc.run_vehicle(sessions, plans, "IDX", max_hold=bars))
            s_opt = stats(smc.run_vehicle(sessions, plans, "OPT", max_hold=bars))
            s_fut = stats(smc.run_vehicle(sessions, plans, "FUT", max_hold=bars))
            hold[f"{bars} bars"] = {
                "idx": {"net": s_idx.get("net"), "pf": s_idx.get("pf"),
                        "win": s_idx.get("win_rate"), "t": s_idx.get("t")},
                "opt": {"net": s_opt.get("net"), "pf": s_opt.get("pf"),
                        "dd": s_opt.get("max_dd")},
                "fut": {"net": s_fut.get("net"), "pf": s_fut.get("pf")},
            }
        base = smc.run_vehicle(sessions, plans, "OPT", max_hold=12)
        tr, te = split(base)
        by_side = {
            side: stats([r for r in base if r.side == side])
            for side in ("L", "S")
        }
        iv_sens = {}
        base_iv = of.IV
        for iv in (0.10, 0.12, 0.14, 0.18, 0.22, 0.28):
            of.IV = iv
            s_ = stats(smc.run_vehicle(sessions, plans, "OPT", max_hold=12))
            iv_sens[f"{int(iv*100)}%"] = {"net": s_["net"], "pf": s_["pf"],
                                          "dd": s_["max_dd"]}
        of.IV = base_iv
        report[name] = {
            "hold_sens": hold, "iv_sens": iv_sens,
            "side_split": by_side,
            "train": stats(tr), "test": stats(te),
            "dte": dte_buckets(base, sessions),
            "monthly": {r.day[:7]: 0 for r in base} | {
                k: round(sum(r.pnl for r in base if r.day[:7] == k))
                for k in sorted({r.day[:7] for r in base})},
        }
        m = report[name]["monthly"]
        report[name]["month_pos"] = {
            "n": len(m), "positive": sum(1 for v in m.values() if v > 0),
            "best": max(m.values()), "worst": min(m.values())}

        print(f"\n=== {name}")
        for k, v in hold.items():
            print(f"  hold {k:<8} IDX net={v['idx']['net']:>7} PF={v['idx']['pf']:<5} "
                  f"t={v['idx']['t']:<6} | OPT net={v['opt']['net']:>9,} "
                  f"PF={v['opt']['pf']:<5} DD={v['opt']['dd']:>9,} "
                  f"| FUT net={v['fut']['net']:>9,} PF={v['fut']['pf']}")
        print(f"  IV      {iv_sens}")
        print(f"  sides   {{{', '.join(f'{k}: n={v['trades']} net={v['net']:,} PF={v['pf']}' for k, v in by_side.items())}}}")
        tst = report[name]["test"]
        print(f"  test    n={tst.get('trades', 0)} net={tst.get('net', 0):,} "
              f"PF={tst.get('pf', 0)}")
        print(f"  DTE     { {k: (v['net'], v['pf'], v['trades']) for k, v in report[name]['dte'].items()} }")
        print(f"  months  {report[name]['month_pos']}")

    path = ROOT / "output" / "smc_sensitivity_20261204.json"
    path.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    print(f"\nSaved: {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
