"""Head-to-head: SMT trap + extreme OB vs ORB on the same NIFTY 5m data.

Four comparisons, all on the same sessions / costs / option model:

  1. ORB paper rules (2 consecutive closes beyond OR + VWAP, premium
     stop 25% / target 35%, 12-bar max hold) - up to 2 entries/day, which is
     what the repo's corrected opt-vs-fut baseline used.
  2. Same ORB, capped at 1 entry/day so it matches SMT's trade frequency.
  3. SMT trap + extreme OB with its own structural stop/target, 1/day.
  4. SMT entry with ORB's premium exits (25%/35%, 12 bars) to isolate the
     signal from the exit rules.

Vehicles: OPT (ATM weekly BS, IV 14%, theta) and FUT (lot 50/75, full costs).
Train 2019-2024, test 2025-2026.

Usage: python scripts/research_smt_vs_orb.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import research_own_strategy as rs  # noqa: E402
import research_nifty_opt_vs_fut as of  # noqa: E402
import research_smc_rules as smc  # noqa: E402
from research_fib_golden_zone2 import (  # noqa: E402
    build_sessions, split, stats, ts,
)

TRAIN_END = rs.TRAIN_END


def plum_frac(plans: Sequence[Optional[smc.Plan]]) -> Dict[str, Dict[int, str]]:
    """SMT entry bars -> signal dict for of.simulate (entry at i+1)."""
    out = {}
    for s, p in plans:
        if p and p.entry_idx >= 1:
            out[s["day"]] = {p.entry_idx - 1: "CE" if p.long_ else "PE"}
    return out


def orb_plans(sessions, max_entries: int = 1) -> List[Optional[smc.Plan]]:
    """Textbook ORB: range stop (opposite side) + 1:1 range target."""
    plans: List[Optional[smc.Plan]] = []
    for s in sessions:
        sig = rs.signals_orb(s, {"confirm": 2})
        p = None
        taken = 0
        for i in sorted(sig):
            if taken >= max_entries:
                break
            if i + 1 >= len(s["open"]):
                continue
            kind = sig[i]
            hi, lo = s["orb_high"], s["orb_low"]
            rng = hi - lo
            entry = float(s["open"][i + 1])
            if kind == "CE":
                stop, tgt = lo, hi + rng
                long_ = True
                risk = entry - stop
            else:
                stop, tgt = hi, lo - rng
                long_ = False
                risk = stop - entry
            if risk < 2.0 or risk > 0.06 * entry:
                continue
            plans.append(smc.Plan(i + 1, long_, stop, tgt, "orb_native", risk,
                                  abs(tgt - entry) / risk))
            taken += 1
            p = plans[-1]
            break
        if p is None:
            plans.append(None)
    return plans


def monthly(rows) -> Dict[str, int]:
    out: Dict[str, int] = {}
    for r in rows:
        out[r.day[:7]] = out.get(r.day[:7], 0) + r.pnl
    return {k: round(v) for k, v in sorted(out.items())}


def month_pos(rows) -> Dict[str, Any]:
    m = monthly(rows)
    v = list(m.values())
    return {"months": len(v), "positive": sum(1 for x in v if x > 0),
            "best": max(v) if v else 0, "worst": min(v) if v else 0}


def dte_buckets(rows, sessions) -> Dict[str, Any]:
    by_day = {s["day"]: s["dte"] for s in sessions}
    out: Dict[str, list] = {}
    for r in rows:
        d = by_day.get(r.day, 3.0)
        k = "<=1" if d <= 1 else ("1-2" if d <= 2 else ("2-3" if d <= 3 else ">3"))
        out.setdefault(k, []).append(r)
    return {k: stats(v) for k, v in sorted(out.items())}


def run_sig(sessions, signal_by_day: Dict[str, Dict[int, str]], vehicle: str,
            max_daily: int, stop_frac: float = 0.25,
            target_frac: float = 0.35, hold: int = 12) -> List:
    def fn(sess, _p):
        return signal_by_day.get(sess["day"], {})
    old_daily = of.MAX_DAILY
    of.MAX_DAILY = max_daily
    try:
        return of.simulate(sessions, fn, {}, vehicle=vehicle,
                           stop_frac=stop_frac, target_frac=target_frac,
                           max_hold=hold, label="x")
    finally:
        of.MAX_DAILY = old_daily


def headline(rows, label: str) -> Dict[str, Any]:
    tr, te = split(rows)
    return {"label": label, "full": stats(rows, label),
            "train": stats(tr), "test": stats(te),
            "yearly": {y: round(sum(r.pnl for r in rows if r.day[:4] == y))
                       for y in sorted({r.day[:4] for r in rows})}}


def topn(rows, sessions, ks=(5, 10, 20)) -> Dict[str, Any]:
    """Profit concentration: what is left after the biggest winners."""
    dte = {s["day"]: s["dte"] for s in sessions}
    net = sum(r.pnl for r in rows)
    out: Dict[str, Any] = {
        "n": len(rows), "net": net,
        "dte_le1_share_pct": round(
            100.0 * sum(r.pnl for r in rows if dte.get(r.day, 9) <= 1) / net, 1)
        if net else 0.0,
        "top5": [{"day": r.day, "dte": round(dte.get(r.day, 9), 2),
                  "reason": r.reason, "pnl": round(r.pnl),
                  "entry_prem": round(r.entry, 1)}
                 for r in sorted(rows, key=lambda x: x.pnl, reverse=True)[:5]],
    }
    for k in ks:
        drop = {id(r) for r in sorted(rows, key=lambda x: x.pnl,
                                      reverse=True)[:k]}
        keep = [r for r in rows if id(r) not in drop]
        s = stats(keep)
        te = stats(split(keep)[1])
        out[f"ex_top{k}"] = {"n": s["trades"], "net": s["net"], "pf": s["pf"],
                             "test_net": te.get("net", 0),
                             "test_pf": te.get("pf", 0)}
    return out


def gate_sweep(sessions, orb_signals, smt_plans, orb_native
               ) -> Dict[str, Dict[str, Any]]:
    """Entry-floor sensitivity. Engine default is 09:45; live ORB waits to 10:00."""
    saved = (smc.GATE_MIN, of.GATE_MIN)
    out: Dict[str, Dict[str, Any]] = {}
    try:
        for gate in (0, 30, 45):
            smc.GATE_MIN = gate
            of.GATE_MIN = gate
            row: Dict[str, Any] = {}
            books = (
                ("ORB prem 1/day", run_sig(sessions, orb_signals, "OPT", 1)),
                ("ORB prem 2/day", run_sig(sessions, orb_signals, "OPT", 2)),
                ("ORB textbook", smc.run_vehicle(sessions, orb_native, "OPT", 12)),
                ("SMT native", smc.run_vehicle(sessions, smt_plans, "OPT", 12)),
            )
            for label, rows in books:
                s = stats(rows)
                te = stats(split(rows)[1])
                row[label] = {"n": s["trades"], "net": s["net"], "pf": s["pf"],
                              "dd": s["max_dd"], "t": s["t"],
                              "test_n": te.get("trades", 0),
                              "test_net": te.get("net", 0),
                              "test_pf": te.get("pf", 0)}
            out[f"gate{gate}"] = row
    finally:
        smc.GATE_MIN, of.GATE_MIN = saved
    return out


def main() -> int:
    frame = rs.load_frame()
    sessions = build_sessions(frame)
    analyzed = [smc.analyze(s, k=2) for s in sessions]
    print(f"sessions={len(sessions)}  {sessions[0]['day']} .. {sessions[-1]['day']}")
    print("DATA: NIFTY 5m index only. No 1m, no real option/futures bars.\n")

    smt_plans = [smc.plan_smc(a, zone_kind="ob", require_two=True, min_rr=1.0)
                 for a in analyzed]
    smt_signals = plum_frac(list(zip(sessions, smt_plans)))
    orb_signals = {s["day"]: rs.signals_orb(s, {"confirm": 2}) for s in sessions}
    orb_native = orb_plans(sessions, max_entries=1)

    variants = {
        "ORB paper 2/day (prem 25/35)": ("sig", orb_signals, 2),
        "ORB paper 1/day (prem 25/35)": ("sig", orb_signals, 1),
        "ORB textbook (range stop, 1:1, 1/day)": ("idx", orb_native, 1),
        "SMT native (structure stop, 1/day)": ("idx", smt_plans, 1),
        "SMT + ORB exits (prem 25/35, 1/day)": ("sig", smt_signals, 1),
    }

    report: Dict[str, Any] = {"data_note": "5m analogue; no 1m data in repo",
                              "variants": {}}
    for name, (kind, payload, max_daily) in variants.items():
        per = {}
        for veh in ("OPT", "FUT"):
            if kind == "idx":
                rows = smc.run_vehicle(sessions, payload, veh, max_hold=12)
            else:
                rows = run_sig(sessions, payload, veh, max_daily)
            h = headline(rows, veh)
            per[veh] = {**h,
                        "monthly": month_pos(rows) if rows else {},
                        "dte": dte_buckets(rows, sessions) if veh == "OPT" and rows else {}}
        report["variants"][name] = per
        f = per["OPT"]["full"]
        t = per["OPT"]["test"]
        fut = per["FUT"]["full"]
        print(name)
        print(f"  OPT n={f['trades']:>4} win={f['win_rate']:>5.1f}% net={f['net']:>10,} "
              f"PF={f['pf']:>5.2f} DD={f['max_dd']:>10,} avg={f['avg']:>7,} "
              f"t={f['t']:>6.2f} | test n={t.get('trades', 0)} "
              f"net={t.get('net', 0):>9,} PF={t.get('pf', 0)}")
        print(f"  FUT n={fut['trades']:>4} win={fut['win_rate']:>5.1f}% "
              f"net={fut['net']:>10,} PF={fut['pf']:>5.2f} "
              f"DD={fut['max_dd']:>10,}")
        print(f"  OPT yearly {per['OPT']['yearly']}")
        print(f"  months     {per['OPT']['monthly']}")
        if veh == "OPT" and per["OPT"]["dte"]:
            print(f"  DTE        { {k: (v.get('net'), v.get('pf'), v.get('trades')) for k, v in per['OPT']['dte'].items()} }")
        print()

    # --- IV and hold sensitivity for the two headline option books ---------
    print("SENSITIVITY (options)")
    sens = {}
    for name, (kind, payload, max_daily) in (
            ("ORB paper 1/day", ("sig", orb_signals, 1)),
            ("SMT native 1/day", ("idx", smt_plans, 1)),
            ("SMT + ORB exits", ("sig", smt_signals, 1))):
        row = {}
        base_iv = of.IV
        for iv in (0.10, 0.14, 0.18, 0.22, 0.28):
            of.IV = iv
            if kind == "idx":
                rows = smc.run_vehicle(sessions, payload, "OPT", max_hold=12)
            else:
                rows = run_sig(sessions, payload, "OPT", max_daily)
            s_ = stats(rows)
            row[f"iv{int(iv*100)}"] = {"net": s_["net"], "pf": s_["pf"]}
        of.IV = base_iv
        for hold in (6, 12, 24, 48):
            if kind == "idx":
                rows = smc.run_vehicle(sessions, payload, "OPT", max_hold=hold)
            else:
                rows = run_sig(sessions, payload, "OPT", max_daily,
                               hold=hold)
            s_ = stats(rows)
            row[f"h{hold}"] = {"net": s_["net"], "pf": s_["pf"],
                              "dd": s_["max_dd"]}
        sens[name] = row
        print(f"  {name:<22} {row}")
    report["sensitivity"] = sens

    # --- entry-floor sensitivity (engine 09:45 vs live ORB 10:00) ----------
    print("\nENTRY-FLOOR SENSITIVITY (options, 12-bar hold)")
    gates = gate_sweep(sessions, orb_signals, smt_plans, orb_native)
    report["gate_sweep"] = gates
    for g, row in gates.items():
        print(f"  {g:<7} " + " | ".join(
            f"{k}: net={v['net']:,} pf={v['pf']} dd={v['dd']:,} "
            f"test={v['test_net']:,}/{v['test_pf']}"
            for k, v in row.items()))

    # --- profit concentration ---------------------------------------------
    print("\nCONCENTRATION (options, 12-bar hold, 09:45 gate)")
    gap_signals = {s["day"]: rs.signals_gap(
        s, {"gap_pct": 0.4, "entry_min": 30, "confirm": True})
        for s in sessions}
    books = {
        "ORB prem 1/day": run_sig(sessions, orb_signals, "OPT", 1),
        "ORB prem 2/day": run_sig(sessions, orb_signals, "OPT", 2),
        "ORB textbook": smc.run_vehicle(sessions, orb_native, "OPT", 12),
        "SMT native": smc.run_vehicle(sessions, smt_plans, "OPT", 12),
        "SMT + ORB exits": run_sig(sessions, smt_signals, "OPT", 1),
        "GAP-FADE": run_sig(sessions, gap_signals, "OPT", 1, stop_frac=0.20,
                            target_frac=0.30, hold=30),
    }
    conc = {k: topn(v, sessions) for k, v in books.items()}
    report["concentration"] = conc
    for k, v in conc.items():
        print(f"  {k:<17} n={v['n']:>4} net={v['net']:>9,} "
              f"dte<=1={v['dte_le1_share_pct']:>5.1f}% "
              f"ex5={v['ex_top5']['net']:>9,}/{v['ex_top5']['pf']:.2f} "
              f"ex10={v['ex_top10']['net']:>9,}/{v['ex_top10']['pf']:.2f} "
              f"ex20={v['ex_top20']['net']:>9,}/{v['ex_top20']['pf']:.2f} "
              f"| test ex5={v['ex_top5']['test_net']:,} "
              f"ex20={v['ex_top20']['test_net']:,}")
        print(f"    top5 {v['top5']}")

    path = ROOT / "output" / "smt_vs_orb_20261205.json"
    path.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    print(f"\nSaved: {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
