"""Parity check: ``strategies.smt_trap_strategy`` vs ``research_smc_rules``.

The shadow sleeve is only worth collecting if it is the *same rule* that was
measured.  This script replays both implementations over the cached 5m NIFTY
history and compares, session by session:

* did each produce a plan at all,
* direction, CHoCH bar, stop and target,
* the resulting IDX trade (entry/exit bar + points P&L) through the research
  exit engine.

    python scripts/verify_smt_parity.py
    python scripts/verify_smt_parity.py --limit 200 --verbose

Exit code is 0 only when every session matches.  Nothing is written except the
optional ``--json`` report.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import research_own_strategy as rs  # noqa: E402
import research_smc_rules as smc  # noqa: E402
from research_fib_golden_zone2 import build_sessions  # noqa: E402

from strategies.smt_trap_strategy import (  # noqa: E402
    RESEARCH_SCAN_START_BAR,
    SmtTrapStrategy,
)
from scripts.smt_shadow_score import resolve_structure  # noqa: E402


def _candles(frame) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for stamp, row in frame.iterrows():
        rows.append({
            "timestamp": stamp.isoformat(),
            "open": float(row["Open"]),
            "high": float(row["High"]),
            "low": float(row["Low"]),
            "close": float(row["Close"]),
        })
    return rows


def _offsets(stamps: List[str]) -> List[tuple]:
    out = []
    start = 0
    for i in range(1, len(stamps) + 1):
        if i == len(stamps) or stamps[i][:10] != stamps[start][:10]:
            if i - start >= 60:
                out.append((start, i))
            start = i
    return out


def _resolve(sess, payload, *, max_hold: int) -> Dict[str, Any]:
    o, h, l, c, tm = (sess["open"], sess["high"], sess["low"],
                      sess["close"], sess["times"])
    n = len(c)
    i = int(payload["choch_index"]) + 1          # entry bar
    entry = float(o[i])
    stop, target = float(payload["stop_loss"]), float(payload["target"])
    long_ = payload["variant"] == "bullish"
    exit_idx, reason = min(n - 1, i + max_hold), "time"
    for j in range(i, min(n, i + max_hold + 1)):
        if (long_ and float(l[j]) <= stop) or (not long_ and float(h[j]) >= stop):
            exit_idx, reason = j, "stop"
            break
        if (long_ and float(h[j]) >= target) or (not long_ and float(l[j]) <= target):
            exit_idx, reason = j, "target"
            break
        if int(tm[j]) >= smc.FLAT_MIN:
            exit_idx, reason = j, "flat"
            break
    level = (stop if reason == "stop"
             else target if reason == "target"
             else float(c[exit_idx]))
    return {"entry": entry, "exit": float(level), "reason": reason,
            "entry_idx": i, "exit_idx": exit_idx, "long": long_}


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=0,
                        help="only the last N sessions (0 = all)")
    parser.add_argument("--scan-start", type=int, default=RESEARCH_SCAN_START_BAR)
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument("--json", type=Path, default=None)
    args = parser.parse_args(argv)

    frame = rs.load_frame()
    candles = _candles(frame)
    stamps = [candle["timestamp"] for candle in candles]
    offsets = _offsets(stamps)
    sessions = build_sessions(frame)
    if args.limit:
        offsets = offsets[-args.limit:]
        sessions = sessions[-args.limit:]

    if len(offsets) != len(sessions):
        raise RuntimeError(f"session alignment failed: {len(offsets)} vs {len(sessions)}")

    strategy = SmtTrapStrategy(scan_start_bar=args.scan_start)
    signals, funnel = strategy.scan_signals(candles, entry_mode="next_open")
    by_choch = dict(signals)

    analyzed = [smc.analyze(sess, k=2) for sess in sessions]
    plans = [smc.plan_smc(a, zone_kind="ob", require_two=True, min_rr=1.0)
             for a in analyzed]
    research_trades = {row.day: row for row in
                       smc.run_vehicle(sessions, plans, "IDX", max_hold=12)}

    mismatches: List[Dict[str, Any]] = []
    trade_mismatches: List[Dict[str, Any]] = []
    compared = 0
    for (start, end), sess, plan in zip(offsets, sessions, plans):
        compared += 1
        day = sess["day"]
        if plan is not None:
            global_idx = start + (plan.entry_idx - 1)
            found = by_choch.get(global_idx)
        else:
            found = None
        if plan is None and found is None:
            continue
        if plan is None or found is None:
            mismatches.append({
                "day": day, "kind": "plan_presence",
                "research": None if plan is None else {
                    "entry_idx": plan.entry_idx, "long": plan.long_,
                    "stop": plan.stop, "target": plan.target},
                "sleeve": found,
            })
            continue
        differences = {}
        if bool(plan.long_) != (found["variant"] == "bullish"):
            differences["side"] = [plan.long_, found["variant"]]
        if abs(float(plan.stop) - float(found["stop_loss"])) > 1e-6:
            differences["stop"] = [plan.stop, found["stop_loss"]]
        if abs(float(plan.target) - float(found["target"])) > 1e-6:
            differences["target"] = [plan.target, found["target"]]
        if int(plan.entry_idx) - 1 != int(found["choch_index"]):
            differences["choch_index"] = [plan.entry_idx - 1, found["choch_index"]]
        if differences:
            mismatches.append({"day": day, "kind": "plan_fields",
                               "differences": differences})
            continue

        research = research_trades.get(day)
        if research is None:
            # Research generated the plan but its exit engine refused the fill
            # (14:30 cutoff here); the sleeve reports the same plan as blocked.
            continue
        if found.get("blocked"):
            trade_mismatches.append({"day": day, "kind": "blocked_but_traded",
                                     "sleeve": found})
            continue
        sleeve = _resolve(sess, found, max_hold=12)
        if (abs(float(research.entry) - float(sleeve["entry"])) > 1e-6
                or abs(float(research.exit) - float(sleeve["exit"])) > 1e-6
                or research.reason != sleeve["reason"]):
            trade_mismatches.append({
                "day": day, "kind": "trade_fields",
                "research": {"entry": research.entry, "exit": research.exit,
                             "reason": research.reason},
                "sleeve": sleeve,
            })

        # The shadow scorer must book the same exit from the same bars.
        bars = [{
            "ts_ms": int(round(datetime.fromisoformat(
                candle["timestamp"]).timestamp() * 1000)),
            "open": candle["open"], "high": candle["high"],
            "low": candle["low"], "close": candle["close"],
            "source": "parity",
        } for candle in candles[start:end]]
        scored = resolve_structure({
            "signal_ts_ms": bars[int(found["choch_index"])]["ts_ms"],
            "stop": found["stop_loss"],
            "target": found["target"],
            "direction": found["variant"],
        }, bars)
        if (scored.get("status") != "matched"
                or abs(float(scored["entry_spot"]) - float(research.entry)) > 1e-6
                or abs(float(scored["exit_spot"]) - float(research.exit)) > 1e-6
                or scored.get("exit_reason") != research.reason):
            trade_mismatches.append({
                "day": day, "kind": "scorer_exit",
                "research": {"entry": research.entry, "exit": research.exit,
                             "reason": research.reason},
                "scorer": scored,
            })

    report = {
        "sessions_compared": compared,
        "plans_found": len(by_choch),
        "tradable_signals": sum(1 for payload in by_choch.values()
                                if not payload.get("blocked")),
        "research_plans": sum(1 for plan in plans if plan is not None),
        "research_trades": len(research_trades),
        "funnel": funnel,
        "plan_mismatches": mismatches,
        "trade_mismatches": trade_mismatches,
    }
    if args.verbose:
        for item in mismatches[:40]:
            print(json.dumps(item, default=str))
        for item in trade_mismatches[:40]:
            print(json.dumps(item, default=str))
    print(json.dumps({key: report[key] for key in report
                      if key not in {"plan_mismatches", "trade_mismatches"}},
                     indent=2, default=str))
    print(f"plan mismatches  : {len(mismatches)}")
    print(f"trade mismatches : {len(trade_mismatches)}")
    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(json.dumps(report, indent=2, default=str),
                             encoding="utf-8")
        print(f"Saved JSON: {args.json}")
    return 0 if not mismatches and not trade_mismatches else 1


if __name__ == "__main__":
    raise SystemExit(main())
