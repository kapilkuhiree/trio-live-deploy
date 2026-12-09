"""Detailed report for the NIFTY Fibonacci Golden Zone (5m analogue) test.

Builds on research_fib_golden_zone2.py and adds:
  * monthly / yearly stability for index, futures and options
  * DTE buckets (does the P&L depend on expiry-day gamma?)
  * IV sensitivity for the option leg
  * slippage/cost sensitivity for futures
  * R-multiple distribution of the as-described variant

Run:
    python scripts/research_fib_golden_zone_report.py
"""

from __future__ import annotations

import json
import sys
from datetime import date
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import statistics as st  # noqa: E402

import research_fib_golden_zone2 as f  # noqa: E402
import research_own_strategy as rs  # noqa: E402
import research_nifty_opt_vs_fut as of  # noqa: E402

TRAIN_END = rs.TRAIN_END

CANDIDATES = {
    "as_described": dict(
        label="As described: short, ribbon+RSI, SL just above 61.8%, target DAY LOW",
        kw=dict(first_bars=6, side="short", confirm="ribbon_rsi", stop_buffer=0.0,
                target="dayedge", rr=0.0, trail=False, max_hold=75)),
    "short_wide": dict(
        label="Short variant: SL 0.15x leg beyond 61.8%, measured move, trail",
        kw=dict(first_bars=6, side="short", confirm="ribbon_rsi", stop_buffer=0.15,
                target="measured", rr=0.0, trail=True, max_hold=75)),
    "long_2r": dict(
        label="Long mirror: no ribbon/RSI filter, SL 0.15x leg, 2R, trail",
        kw=dict(first_bars=6, side="long", confirm="none", stop_buffer=0.15,
                target="rr", rr=2.0, trail=True, max_hold=75)),
}


def month_key(day: str) -> str:
    return day[:7]


def monthly(rows: Sequence[f.Trade]) -> Dict[str, int]:
    out: Dict[str, int] = {}
    for r in rows:
        out[month_key(r.day)] = out.get(month_key(r.day), 0) + r.pnl
    return {k: round(v) for k, v in sorted(out.items())}


def month_stats(rows: Sequence[f.Trade]) -> Dict[str, Any]:
    m = monthly(rows)
    vals = list(m.values())
    return {"months": len(vals),
            "positive": sum(1 for v in vals if v > 0),
            "best": max(vals) if vals else 0,
            "worst": min(vals) if vals else 0}


def dte_buckets(rows: Sequence[f.Trade], sessions) -> Dict[str, Dict[str, Any]]:
    dte_by_day = {s["day"]: s["dte"] for s in sessions}
    buckets: Dict[str, List[f.Trade]] = {}
    for r in rows:
        d = dte_by_day.get(r.day, 3.0)
        key = "<=1" if d <= 1 else ("1-2" if d <= 2 else ("2-3" if d <= 3 else ">3"))
        buckets.setdefault(key, []).append(r)
    return {k: f.stats(v) for k, v in sorted(buckets.items())}


def r_distribution(trades: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    rs_ = sorted(t["r"] for t in trades)
    n = len(rs_)
    if not n:
        return {}
    return {"mean": round(st.mean(rs_), 2), "median": round(st.median(rs_), 2),
            "min": round(rs_[0], 2), "max": round(rs_[-1], 2),
            "gt1": round(sum(1 for x in rs_ if x > 1) / n * 100, 1),
            "lt-1": round(sum(1 for x in rs_ if x < -1) / n * 100, 1)}


def main() -> int:
    frame = rs.load_frame()
    sessions = f.build_sessions(frame)
    zones = {s["day"]: f.zone(s, 6, 0.5) for s in sessions}

    report: Dict[str, Any] = {"meta": {
        "data": "NIFTY spot index, 5-minute, 2019-01-01..2026-11-19 (1,945 sessions)",
        "note": "5m analogue of the 1-minute strategy; no 1m data in repo",
        "train_end": TRAIN_END.isoformat(),
        "option_model": "ATM weekly BS, IV 14%, intraday theta, repo cost model",
        "futures_model": "NIFTY fut, lot 50 (<2024-11-20) / 75 after, STT+bkg+GST"
                         "+stamp+0.25pt slippage/side",
    }, "candidates": {}}

    for key, cfg in CANDIDATES.items():
        kw = dict(cfg["kw"])
        fb = kw.pop("first_bars")
        zz = [f.zone(s, fb, 0.5) for s in sessions]
        rows_idx = f.run_index(sessions, zz, **kw)
        rows_fut = f.run_futures(sessions, zz, **kw)
        rows_opt = f.run_options(sessions, zz, **kw)

        idx_r = []
        for s, z in zip(sessions, zz):
            if not z:
                continue
            d = f.decide(s, z, **kw)
            if d:
                ex = d["exit"]
                g = (ex - d["entry"]) if d["long"] else (d["entry"] - ex)
                idx_r.append({"day": s["day"], "r": g / d["risk"],
                              "risk": d["risk"], "leg": z["leg"]})

        opt_years: Dict[str, int] = {}
        for r in rows_opt:
            opt_years[r.day[:4]] = opt_years.get(r.day[:4], 0) + r.pnl
        fut_years: Dict[str, int] = {}
        for r in rows_fut:
            fut_years[r.day[:4]] = fut_years.get(r.day[:4], 0) + r.pnl

        # IV sensitivity (options only)
        iv_sens = {}
        base_iv = of.IV
        for iv in (0.10, 0.12, 0.14, 0.18, 0.22, 0.28):
            of.IV = iv
            rows = f.run_options(sessions, zz, **kw)
            s_ = f.stats(rows)
            iv_sens[f"{int(iv*100)}%"] = {"net": s_["net"], "pf": s_["pf"],
                                          "win": s_["win_rate"],
                                          "dd": s_["max_dd"]}
        of.IV = base_iv

        # futures slippage sensitivity (points per side)
        fut_sens = {}
        for slip in (0.0, 0.25, 0.5, 1.0, 2.0):
            old = of.FUT_SLIP_POINTS
            # patch module constant used by futures_cost default
            import research_fib_golden_zone2 as self_mod
            rows = []
            for s, z in zip(sessions, zz):
                if not z:
                    continue
                d = f.decide(s, z, **kw)
                if not d:
                    continue
                entry, ex = d["entry"], d["exit"]
                gross = (ex - entry) if d["long"] else (entry - ex)
                qty = f.fut_lot(s["day"])
                cost = of.futures_cost(entry, ex, qty, slip_points=slip)
                rows.append(f.Trade(s["day"], kw["side"], "", "", entry, ex,
                                    gross * qty - cost, d["reason"], d["risk"],
                                    "FUT", qty))
            st_ = f.stats(rows)
            fut_sens[f"{slip}pt"] = {"net": st_["net"], "pf": st_["pf"]}
            of.FUT_SLIP_POINTS = old

        report["candidates"][key] = {
            "label": cfg["label"],
            "params": cfg["kw"],
            "index": {"full": f.stats(rows_idx), "yearly": f.by_year(rows_idx),
                      "monthly": month_stats(rows_idx), "r": r_distribution(idx_r)},
            "futures": {"full": f.stats(rows_fut), "yearly": fut_years,
                        "monthly": month_stats(rows_fut), "slip_sens": fut_sens},
            "options": {"full": f.stats(rows_opt), "yearly": opt_years,
                        "monthly": month_stats(rows_opt),
                        "dte": dte_buckets(rows_opt, sessions),
                        "iv_sens": iv_sens},
        }

        c = report["candidates"][key]
        print(f"\n=== {cfg['label']}")
        print(f"  IDX  {c['index']['full']}")
        print(f"  FUT  {c['futures']['full']}")
        print(f"  OPT  {c['options']['full']}")
        print(f"  OPT yearly {opt_years}")
        print(f"  FUT yearly {fut_years}")
        print(f"  monthly(OPT) {c['options']['monthly']}")
        print(f"  DTE(OPT) { {k: (v.get('net'), v.get('pf'), v.get('trades')) for k, v in c['options']['dte'].items()} }")
        print(f"  IV sens  {iv_sens}")
        print(f"  FUT slip {fut_sens}")
        print(f"  index R  {c['index']['r']}")

    path = ROOT / "output" / "fib_golden_zone_report_20261204.json"
    path.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    print(f"\nSaved: {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
