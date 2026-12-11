"""Performance statistics that a trader can defend.

R-multiples are the unit of account: 1R = the amount risked on the trade, so
PF and win rate stay comparable across instruments, premiums and position
sizes.  Drawdown is reported in R and as a percentage of the R-peak.
"""
from __future__ import annotations

import math
from typing import Dict, Iterable, List, Sequence


def _curve(rs: Sequence[float]) -> List[float]:
    out, total = [], 0.0
    for r in rs:
        total += r
        out.append(total)
    return out


def max_drawdown(rs: Sequence[float]) -> Dict[str, float]:
    """Drawdown in R.  Because 1R is the amount risked on the trade, a
    drawdown of 8R is also "8% of equity" for a book that risks 1% per trade -
    that is the only percentage that means anything after normalising size."""
    peak, worst = 0.0, 0.0
    for value in _curve(rs):
        peak = max(peak, value)
        worst = max(worst, peak - value)
    return {"max_dd_r": round(worst, 3), "max_dd_pct": round(worst, 2)}


def profit_factor(rs: Sequence[float]) -> float:
    gross_win = sum(r for r in rs if r > 0)
    gross_loss = -sum(r for r in rs if r < 0)
    if gross_loss <= 0:
        return float("inf") if gross_win > 0 else 0.0
    return gross_win / gross_loss


def streaks(rs: Sequence[float]) -> Dict[str, int]:
    best_win = best_loss = cur_win = cur_loss = 0
    for r in rs:
        if r > 0:
            cur_win, cur_loss = cur_win + 1, 0
        elif r < 0:
            cur_loss, cur_win = cur_loss + 1, 0
        else:
            cur_win = cur_loss = 0
        best_win, best_loss = max(best_win, cur_win), max(best_loss, cur_loss)
    return {"max_win_streak": best_win, "max_loss_streak": best_loss}


def summarise(rs: Iterable[float]) -> Dict[str, float]:
    """Every headline number in one dict. Empty input returns zeros."""
    trades = [float(r) for r in rs]
    n = len(trades)
    if n == 0:
        return {"trades": 0, "win_rate": 0.0, "profit_factor": 0.0,
                "expectancy_r": 0.0, "total_r": 0.0, "avg_win_r": 0.0,
                "avg_loss_r": 0.0, "max_dd_r": 0.0, "max_dd_pct": 0.0,
                "sharpe": 0.0, "sortino": 0.0, "recovery": 0.0,
                "max_win_streak": 0, "max_loss_streak": 0}

    wins = [r for r in trades if r > 0]
    losses = [r for r in trades if r < 0]
    mean = sum(trades) / n
    var = sum((r - mean) ** 2 for r in trades) / max(1, n - 1)
    sd = math.sqrt(var)
    downside = [min(0.0, r) for r in trades]
    dsd = math.sqrt(sum(x * x for x in downside) / n)
    dd = max_drawdown(trades)
    total = sum(trades)

    return {
        "trades": n,
        "win_rate": round(100.0 * len(wins) / n, 2),
        "profit_factor": round(min(profit_factor(trades), 99.0), 3),
        "expectancy_r": round(mean, 4),
        "total_r": round(total, 3),
        "avg_win_r": round(sum(wins) / len(wins), 3) if wins else 0.0,
        "avg_loss_r": round(sum(losses) / len(losses), 3) if losses else 0.0,
        "max_dd_r": dd["max_dd_r"],
        "max_dd_pct": dd["max_dd_pct"],
        "sharpe": round(mean / sd, 3) if sd else 0.0,
        "sortino": round(mean / dsd, 3) if dsd else 0.0,
        "recovery": round(total / dd["max_dd_r"], 3) if dd["max_dd_r"] else 0.0,
        **streaks(trades),
    }


def score(stats: Dict[str, float], *, min_trades: int = 100,
          dd_cap_pct: float = 25.0) -> float:
    """One comparable number for the leaderboard, with the traps built in.

    Rewards profit factor and expectancy, punishes drawdown, and scales the
    whole thing by how much evidence exists.  A config with 20 trades can rank
    below a weaker one with 200 trades, which is the correct ordering: the
    second number is the one you can act on.  Win rate is not rewarded on its
    own - 90% winners with a blown tail is the classic options account killer.
    """
    if stats["trades"] <= 0:
        return 0.0
    pf = min(stats["profit_factor"], 3.0)
    exp = stats["expectancy_r"]
    dd = stats["max_dd_pct"]
    dd_penalty = max(0.0, 1.0 - min(1.0, dd / max(1.0, dd_cap_pct)))
    recovery = min(stats["recovery"], 5.0)
    evidence = min(1.0, stats["trades"] / max(1, min_trades))
    raw = pf * 40.0 * dd_penalty + exp * 30.0 + recovery * 5.0
    return round(raw * evidence, 3)
