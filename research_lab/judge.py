"""Turn a pile of trades into a verdict, and refuse to be impressed.

The rules here exist because every backtest looks good if you let it.  A config
is only allowed to be called "candidate" when it survives all of:

  1. enough trades (default 100) - 12 trades prove nothing
  2. profit on a frozen holdout the sweep never selected on
  3. profit in most walk-forward folds, not just the total
  4. drawdown under the cap
  5. neighbours in parameter space do not fall apart (a knife-edge optimum is
     a curve-fit even when every other test passes)

Anything that fails is reported as "insufficient evidence" or "rejected", never
quietly rounded up to "good".
"""
from __future__ import annotations

import itertools
import random
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from . import metrics
from .templates import TEMPLATES

MIN_TRADES = 100
MIN_HOLDOUT_TRADES = 10
DD_CAP_PCT = 25.0
FOLD_PASS = 0.60


def split_dates(dates: Iterable[str], holdout_frac: float = 0.20,
                min_holdout: int = 5) -> Tuple[List[str], List[str]]:
    uniq = sorted(set(dates))
    hold_n = max(min_holdout, int(round(len(uniq) * holdout_frac)))
    hold_n = min(hold_n, max(1, len(uniq) - 5))
    return uniq[:-hold_n], uniq[-hold_n:]


def fold_map(dates: Sequence[str], k: int = 5) -> Dict[str, int]:
    uniq = sorted(set(dates))
    k = max(2, min(k, len(uniq) // 4 or 2))
    size = len(uniq) / k
    return {d: min(k - 1, int(i / size)) for i, d in enumerate(uniq)}


def _stats(trades: Sequence[Dict[str, Any]]) -> Dict[str, float]:
    return metrics.summarise([t["r"] for t in trades])


def evaluate(trades: Sequence[Dict[str, Any]], *, min_trades: int = MIN_TRADES,
             dd_cap_pct: float = DD_CAP_PCT,
             min_holdout: int = MIN_HOLDOUT_TRADES) -> Dict[str, Any]:
    if not trades:
        return {"verdict": "no trades", "score": 0.0, "trades": 0,
                "stats": _stats([]), "holdout": _stats([]), "folds": [],
                "consistency": 0.0}
    dev_dates, hold_dates = split_dates([t["date"] for t in trades])
    hold_set, dev_set = set(hold_dates), set(dev_dates)
    dev = [t for t in trades if t["date"] in dev_set]
    hold = [t for t in trades if t["date"] in hold_set]
    fmap = fold_map(dev_dates)
    fold_rows = []
    for k in range(max(fmap.values()) + 1 if fmap else 0):
        chunk = [t for t in dev if fmap.get(t["date"]) == k]
        fold_rows.append({"fold": k, "stats": _stats(chunk)})
    positive = sum(1 for row in fold_rows if row["stats"]["total_r"] > 0)
    consistency = positive / len(fold_rows) if fold_rows else 0.0

    dev_stats = _stats(dev)
    hold_stats = _stats(hold)
    score = metrics.score(dev_stats, min_trades=min_trades, dd_cap_pct=dd_cap_pct)

    reasons: List[str] = []
    if dev_stats["trades"] < min_trades:
        reasons.append(f"only {int(dev_stats['trades'])} dev trades (<{min_trades})")
    if hold_stats["trades"] < min_holdout:
        reasons.append(f"only {int(hold_stats['trades'])} holdout trades")
    elif hold_stats["total_r"] <= 0:
        reasons.append("holdout lost money")
    elif hold_stats["profit_factor"] < 1.05:
        reasons.append(f"holdout PF {hold_stats['profit_factor']:.2f} < 1.05")
    if consistency < FOLD_PASS:
        reasons.append(f"only {consistency*100:.0f}% of folds positive")
    if dev_stats["max_dd_pct"] > dd_cap_pct:
        reasons.append(f"dev drawdown {dev_stats['max_dd_pct']:.1f}% > {dd_cap_pct:.0f}%")

    worst = min((t["r"] for t in trades), default=0.0)
    if trades and trades[0].get("premium") == "sell" and worst < -1.5:
        reasons.append(f"short premium slipped to {worst:.2f}R on its worst trade")

    if not reasons:
        verdict = "candidate"
    elif dev_stats["trades"] < min_trades or hold_stats["trades"] < min_holdout:
        verdict = "insufficient evidence"
    else:
        verdict = "rejected"

    return {
        "verdict": verdict,
        "reasons": reasons,
        "score": score,
        "trades": int(dev_stats["trades"] + hold_stats["trades"]),
        "stats": dev_stats,
        "holdout": hold_stats,
        "folds": fold_rows,
        "consistency": round(consistency, 3),
        "worst_r": round(worst, 2),
        "sessions": len(set(t["date"] for t in trades)),
        "first": min(t["date"] for t in trades),
        "last": max(t["date"] for t in trades),
        "priced_real": sum(1 for t in trades if t.get("priced") == "real"),
        "priced_model": sum(1 for t in trades if t.get("priced") == "model"),
    }


def sample_params(template: str, n: int, seed: int = 7) -> List[Dict[str, Any]]:
    """Random search over the declared grid, anchor first, no duplicates.

    Random search beats a full grid here for one reason: the grids multiply to
    ~100k configs per template, and 3000 random draws cover the space well
    enough to find a region, which is all a 60-session sample can support.
    """
    spec = TEMPLATES[template].params
    names = list(spec)
    rng = random.Random(seed)
    seen = set()
    out: List[Dict[str, Any]] = []

    anchor = dict(TEMPLATES[template].anchor)
    if all(k in anchor for k in names):
        out.append(anchor)
        seen.add(tuple(sorted(anchor.items())))

    guard = 0
    while len(out) < n and guard < n * 40:
        guard += 1
        cand = {k: rng.choice(spec[k]) for k in names}
        key = tuple(sorted(cand.items()))
        if key in seen:
            continue
        seen.add(key)
        out.append(cand)
    return out


def neighbours(params: Dict[str, Any], template: str) -> List[Dict[str, Any]]:
    """One-step moves on every numeric/ordinal axis."""
    spec = TEMPLATES[template].params
    out = []
    for key, values in spec.items():
        if key not in params:
            continue
        try:
            idx = list(values).index(params[key])
        except ValueError:
            continue
        for step in (-1, 1):
            j = idx + step
            if 0 <= j < len(values):
                moved = dict(params)
                moved[key] = list(values)[j]
                out.append(moved)
    return out


def stability(template: str, params: Dict[str, Any],
              run: Any, *, min_positive: float = 0.5) -> Dict[str, Any]:
    """`run(params)` must return a trade list.  A real edge survives small
    changes; a curve-fit does not."""
    rows, positive = [], 0
    for moved in neighbours(params, template)[:12]:
        stats = metrics.summarise([t["r"] for t in run(moved)])
        rows.append({"params": moved, "trades": stats["trades"],
                     "total_r": stats["total_r"], "pf": stats["profit_factor"]})
        if stats["trades"] >= 20 and stats["total_r"] > 0:
            positive += 1
    tested = len(rows)
    ratio = positive / tested if tested else 0.0
    return {"tested": tested, "positive": positive,
            "ratio": round(ratio, 3), "ok": tested >= 4 and ratio >= min_positive,
            "rows": rows}
