"""Leaderboard writing and the Telegram digest.

The digest is the only thing the owner reads on most days, so it leads with the
decision, then the number that supports it, then the caveat.  It never says
"validated" for something that only passed a model-priced sweep.
"""
from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

MAX_TG = 3600

# Read order, not score order.  A high score on 18 trades must never sit above
# a lower score that actually passed the judge.
VERDICT_RANK = {"candidate": 0, "fragile": 1, "rejected": 2,
                "insufficient evidence": 3, "no trades": 4}


def read_order(rows: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return sorted(rows, key=lambda r: (VERDICT_RANK.get(r.get("verdict"), 9),
                                       -float(r.get("score") or 0.0)))


def _num(value: Any, digits: int = 2) -> str:
    try:
        return f"{float(value):.{digits}f}"
    except (TypeError, ValueError):
        return "-"


def compact_params(params: Dict[str, Any], limit: int = 6) -> str:
    parts = []
    for key, value in params.items():
        if isinstance(value, bool):
            value = "T" if value else "F"
        elif isinstance(value, float):
            value = f"{value:g}"
        parts.append(f"{key}={value}")
    text = " ".join(parts)
    if len(parts) > limit:
        text = " ".join(parts[:limit]) + f" +{len(parts)-limit}"
    return text


def build(symbol: str, mode: str, data: Dict[str, Any], rows: List[Dict[str, Any]],
          *, configs: int, seconds: float, seed: int,
          caveats: Sequence[str] = ()) -> Dict[str, Any]:
    rows = sorted(rows, key=lambda r: r.get("score", 0.0), reverse=True)
    best_by_template: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        name = row["template"]
        if name not in best_by_template:
            best_by_template[name] = row
    return {
        "generated": datetime.now().astimezone().isoformat(timespec="seconds"),
        "symbol": symbol,
        "mode": mode,
        "seed": seed,
        "configs_tested": configs,
        "seconds": round(seconds, 1),
        "data": data,
        "rows": rows,
        "best_by_template": best_by_template,
        "counts": {
            "candidate": sum(1 for r in rows if r["verdict"] == "candidate"),
            "rejected": sum(1 for r in rows if r["verdict"] == "rejected"),
            "insufficient": sum(1 for r in rows
                                if r["verdict"] == "insufficient evidence"),
            "no trades": sum(1 for r in rows if r["verdict"] == "no trades"),
        },
        "caveats": list(caveats),
    }


def write(board: Dict[str, Any], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(board, fh, indent=2, sort_keys=False)
            fh.write("\n")
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def load(path: Path) -> Optional[Dict[str, Any]]:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def markdown(board: Dict[str, Any], top: int = 12) -> str:
    data = board.get("data", {})
    lines = [
        f"# Research leaderboard - {board['symbol']} ({board['mode']}-priced)",
        "",
        f"generated: {board['generated']}",
        f"data: {data.get('sessions', '?')} sessions "
        f"{data.get('first', '?')} -> {data.get('last', '?')}",
        f"configs tested: {board.get('configs_tested')} in {board.get('seconds')}s",
        "",
        "| # | template | score | PF | exp R | DD % | trades | holdout R | folds | verdict |",
        "|---|----------|-------|----|-------|------|--------|-----------|-------|---------|",
    ]
    for i, row in enumerate(board["rows"][:top], 1):
        stats = row["stats"]
        hold = row.get("holdout", {})
        lines.append(
            f"| {i} | {row['template']} | {_num(row['score'], 1)} | "
            f"{_num(stats.get('profit_factor'))} | {_num(stats.get('expectancy_r'), 3)} | "
            f"{_num(stats.get('max_dd_pct'), 1)} | {int(stats.get('trades', 0))} | "
            f"{_num(hold.get('total_r'), 1)} | "
            f"{sum(1 for f in row.get('folds', []) if f['stats']['total_r'] > 0)}"
            f"/{len(row.get('folds', []))} | {row['verdict']} |")
    lines.append("")
    lines.append("## Parameters (top 5)")
    for i, row in enumerate(board["rows"][:5], 1):
        lines.append(f"{i}. `{row['template']}` {compact_params(row['params'], 99)}")
    if board.get("caveats"):
        lines += ["", "## Caveats", ""] + [f"- {c}" for c in board["caveats"]]
    return "\n".join(lines) + "\n"


def digest(board: Dict[str, Any], *, max_chars: int = MAX_TG) -> str:
    data = board.get("data", {})
    counts = board.get("counts", {})
    head = (f"TRIO research {board['generated'][:16].replace('T', ' ')}\n"
            f"{board['symbol']} | {board['mode']}-priced | "
            f"{data.get('sessions', '?')} sessions "
            f"{data.get('first', '?')} -> {data.get('last', '?')}\n"
            f"{board.get('configs_tested')} configs | "
            f"{counts.get('candidate', 0)} candidate, "
            f"{counts.get('rejected', 0)} rejected, "
            f"{counts.get('insufficient', 0)} unproven")
    lines = [head, "", "Best of each family:"]
    best = read_order((board.get("best_by_template") or {}).values())
    for row in best[:8]:
        stats, hold = row["stats"], row.get("holdout", {})
        folds_ok = sum(1 for f in row.get("folds", []) if f["stats"]["total_r"] > 0)
        why = f" ({row['reasons'][0]})" if row.get("reasons") else ""
        lines.append(
            f"\n{row['template']}  score {_num(row['score'], 0)}\n"
            f"  PF {_num(stats.get('profit_factor'))} | "
            f"exp {_num(stats.get('expectancy_r'), 3)}R | "
            f"DD {_num(stats.get('max_dd_pct'), 1)}% | "
            f"n {int(stats.get('trades', 0))} | "
            f"holdout {_num(hold.get('total_r'), 1)}R | "
            f"folds {folds_ok}/{len(row.get('folds', []))}\n"
            f"  {compact_params(row['params'])}\n"
            f"  -> {row['verdict']}{why}")
    verified = board.get("verified") or {}
    if verified.get("rows"):
        lines.append("\nVerified on real premiums + stress:")
        for row in verified["rows"][:4]:
            st = row.get("stress", {})
            real = row.get("stats", {})
            if row.get("priced_real", 0) == 0:
                lines.append(f"  {row['template']}: no real prints in the "
                             f"archive - cannot verify")
                continue
            lines.append(
                f"  {row['template']}: real exp "
                f"{_num(real.get('expectancy_r'), 3)}R PF "
                f"{_num(real.get('profit_factor'))} n {row['priced_real']} "
                f"-> {row['verdict']}\n"
                f"    stressed exp {_num(st.get('expectancy_r'), 3)}R PF "
                f"{_num(st.get('profit_factor'))} n {st.get('trades', 0)}")
    text = "\n".join(lines)
    caveat = ("\nCaveat: " + "; ".join(board.get("caveats", [])[:3])) \
        if board.get("caveats") else ""
    text += caveat
    if len(text) > max_chars:
        text = text[:max_chars - 40] + "\n[...truncated, see leaderboard.md]"
    return text
