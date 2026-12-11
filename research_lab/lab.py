"""Orchestration: data in, leaderboard out.

One sweep is: load sessions -> draw configs -> backtest -> judge -> rank ->
stability-check the top few -> write the leaderboard.  It is deliberately
single-process and boring so it can run inside a 1-vCPU overnight window
without starving the live runner that starts again at 09:10.
"""
from __future__ import annotations

import json
import os
import time
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from . import data, engine, judge, metrics, options as opt, report
from .templates import SELL_PREMIUM, TEMPLATES

HOME = Path(os.environ.get("TRIO_RESEARCH_HOME", "/opt/trio/research"))
INDEX = HOME / "index.sqlite3"
ANALYTICS = HOME / "options_analytics.sqlite3"
SLIM = HOME / "options_slim.sqlite3"
LEADER = HOME / "leaderboard.json"
LEADER_MD = HOME / "leaderboard.md"
RUNS = HOME / "runs"

CAVEAT_MODEL = ("options repriced with Black-Scholes on archive implied vol - "
                "direction and size are trustworthy, the premium path is a model")
CAVEAT_TINY = ("fewer than 100 sessions: treat every row as a hypothesis, "
               "not a result")
CAVEAT_REAL = "verified rows used real premiums where a print existed"


def paths() -> Dict[str, Path]:
    return {"home": HOME, "index": INDEX, "analytics": ANALYTICS,
            "slim": SLIM, "leader": LEADER}


# --------------------------------------------------------------------- status
def status() -> Dict[str, Any]:
    out: Dict[str, Any] = {"home": str(HOME), "files": {}, "index": [],
                           "options": {}, "leader": None}
    for name, path in (("index", INDEX), ("analytics", ANALYTICS), ("slim", SLIM)):
        out["files"][name] = {
            "path": str(path),
            "exists": Path(path).exists(),
            "mb": round(Path(path).stat().st_size / 1e6, 1) if Path(path).exists() else 0,
        }
    if INDEX.exists():
        out["index"] = data.coverage(INDEX)
    if ANALYTICS.exists() or SLIM.exists():
        try:
            table = opt.iv_by_day(ANALYTICS) if ANALYTICS.exists() else {}
            # Measured vol from the archive's own premiums beats the analytics
            # build, which only covers a couple of days.
            if SLIM.exists() and INDEX.exists():
                for sym in ("NIFTY", "BANKNIFTY"):
                    table.update(opt.iv_from_archive(SLIM, INDEX, sym))
            days = sorted({d for (_, d) in table})
            out["options"]["iv_days"] = len(days)
            out["options"]["iv_first"] = days[0] if days else None
            out["options"]["iv_last"] = days[-1] if days else None
            if days:
                vals = [table[k] for k in table if k[1] == days[-1]]
                out["options"]["iv_last_value"] = round(sum(vals) / len(vals), 4)
        except SystemExit:
            pass
    if SLIM.exists():
        try:
            cal = opt.expiry_calendar(SLIM)
            out["options"]["expiries"] = len(cal)
            out["options"]["next_expiry"] = cal[0].isoformat() if cal else None
            out["options"]["lot_size"] = {s: opt.lot_size(SLIM, s)
                                          for s in ("NIFTY", "BANKNIFTY")}
        except SystemExit:
            pass
    board = report.load(LEADER)
    if board:
        best: List[Dict[str, Any]] = []
        seen: set = set()
        for row in report.read_order(board.get("rows", [])):
            if row["template"] in seen:
                continue
            seen.add(row["template"])
            best.append(row)
            if len(best) >= 3:
                break
        out["leader"] = {
            "generated": board.get("generated"),
            "symbol": board.get("symbol"),
            "mode": board.get("mode"),
            "configs": board.get("configs_tested"),
            "counts": board.get("counts"),
            "top": [{"template": r["template"], "score": r["score"],
                     "verdict": r["verdict"],
                     "params": r["params"]} for r in best],
        }
    return out


# ----------------------------------------------------------------------- sync
def sync_spot() -> Dict[str, Any]:
    """Import the archive's index bars so the lab can run before a Kite pull."""
    if not ANALYTICS.exists():
        raise SystemExit(f"{ANALYTICS} not found - upload options_analytics.sqlite3")
    written = data.import_spot(ANALYTICS, INDEX)
    return {"imported": written, "coverage": data.coverage(INDEX)}


# ---------------------------------------------------------------------- sweep
def _load(symbol: str) -> Tuple[List[engine.Session], Dict[str, Any]]:
    frame = data.load(INDEX, symbol)
    sessions = engine.build_sessions(frame)
    if not sessions:
        raise SystemExit(f"no usable {symbol} sessions in {INDEX}")
    meta = {"sessions": len(sessions),
            "first": sessions[0].day.isoformat(),
            "last": sessions[-1].day.isoformat()}
    return sessions, meta


def _ctx(symbol: str, mode: str, dte_days: int = 1) -> engine.Context:
    if not SLIM.exists():
        raise SystemExit(f"{SLIM} not found - upload options_slim.sqlite3")
    iv = opt.iv_by_day(ANALYTICS) if ANALYTICS.exists() else {}
    # The archive's own premiums are a better vol source than the analytics
    # build (which only covers two days), so they win where they exist.
    measured = opt.iv_from_archive(SLIM, INDEX, symbol)
    iv.update(measured)
    real = opt.real_premiums(SLIM, symbol) if mode == "real" else None
    listed = None
    real_expiries = None
    if real:
        buckets: Dict[Tuple[str, str], set] = {}
        exp_by_day: Dict[str, set] = {}
        for (day, expiry, strike, _kind, _hhmm) in real:
            buckets.setdefault((day, expiry), set()).add(float(strike))
            exp_by_day.setdefault(day, set()).add(date.fromisoformat(expiry))
        listed = {key: sorted(vals) for key, vals in buckets.items()}
        real_expiries = {day: sorted(vals) for day, vals in exp_by_day.items()}
    calendar = opt.expiry_calendar(SLIM)
    return engine.Context(symbol=symbol, lot=opt.lot_size(SLIM, symbol),
                          step=opt.STRIKE_STEP.get(symbol.upper(), 50.0),
                          calendar=calendar, iv_table=iv,
                          real=real, mode=mode, dte_days=dte_days,
                          weekly_weekday=opt.weekly_weekday(calendar),
                          listed=listed, real_expiries=real_expiries)


def sweep(symbol: str = "NIFTY", templates: Optional[Sequence[str]] = None,
          configs_per_template: int = 300, mode: str = "model",
          max_seconds: float = 7200.0, seed: int = 7,
          top: int = 5, stable_top: int = 3) -> Dict[str, Any]:
    names = list(templates) if templates else ["orb"]
    unknown = [n for n in names if n not in TEMPLATES]
    if unknown:
        raise SystemExit(f"unknown template(s): {', '.join(unknown)}")
    sessions, meta = _load(symbol)
    ctx = _ctx(symbol, mode)
    started = time.time()
    rows: List[Dict[str, Any]] = []
    tested = 0

    for name in names:
        params_list = judge.sample_params(name, configs_per_template, seed=seed)
        sell_family = name in SELL_PREMIUM
        min_trades = 60 if sell_family else judge.MIN_TRADES
        min_holdout = 15 if sell_family else judge.MIN_HOLDOUT_TRADES
        for params in params_list:
            if time.time() - started > max_seconds:
                break
            trades = engine.backtest(symbol, sessions, name, params, ctx)
            verdict = judge.evaluate(trades, min_trades=min_trades,
                                     min_holdout=min_holdout)
            tested += 1
            row = {"template": name, "params": params,
                   "score": verdict["score"], "verdict": verdict["verdict"],
                   "reasons": verdict.get("reasons", []),
                   "stats": verdict["stats"], "holdout": verdict["holdout"],
                   "folds": verdict["folds"],
                   "consistency": verdict["consistency"],
                   "sessions": verdict["sessions"],
                   "trades": verdict["trades"]}
            rows.append(row)

    # stability check on the best of each family: rerun neighbours, honest or
    # nothing.  Testing three variants of the same template wastes the budget
    # and tells you nothing about the other seven.
    ranked = sorted(rows, key=lambda r: r["score"], reverse=True)
    to_check: List[Dict[str, Any]] = []
    seen_templates: set = set()
    for row in ranked:
        if row["template"] in seen_templates:
            continue
        seen_templates.add(row["template"])
        to_check.append(row)
        if len(to_check) >= stable_top:
            break
    for row in to_check:
        name = row["template"]
        if row["verdict"] == "no trades":
            continue
        stab = judge.stability(
            name, row["params"],
            lambda p, n=name: engine.backtest(symbol, sessions, n, p, ctx))
        row["stability"] = stab
        if row["verdict"] == "candidate" and not stab["ok"]:
            row["verdict"] = "fragile"
            row["reasons"] = list(row.get("reasons", [])) + [
                f"only {stab['positive']}/{stab['tested']} neighbouring settings hold up"]

    caveats = []
    if mode == "model":
        caveats.append(CAVEAT_MODEL)
    else:
        caveats.append(CAVEAT_REAL)
    if meta["sessions"] < 100:
        caveats.append(CAVEAT_TINY)
    board = report.build(symbol, mode, meta, rows, configs=tested,
                         seconds=time.time() - started, seed=seed,
                         caveats=caveats)
    board["templates"] = names
    board["elapsed_ok"] = time.time() - started <= max_seconds
    RUNS.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    report.write(board, RUNS / f"{stamp}-{symbol}-{mode}.json")
    report.write(board, LEADER)
    LEADER_MD.write_text(report.markdown(board), encoding="utf-8")
    return board


# --------------------------------------------------------------------- verify
def verify(symbol: str = "NIFTY", top: int = 3) -> Dict[str, Any]:
    """Re-run the best rows against real premiums, then stress them.

    Stress means every charge doubled and the fill moved one bar later - the
    two ways a backtest usually lies about a real edge.  A row that survives
    both is worth a paper-trade; a row that only survives the clean run is not.
    """
    board = report.load(LEADER)
    if not board:
        raise SystemExit("no leaderboard yet - run a sweep first")
    sessions, meta = _load(symbol)
    ctx = _ctx(symbol, "real")
    stress_ctx = _ctx(symbol, "model")
    stress_ctx.cost_mult = 2.0
    stress_ctx.entry_delay = 1
    # One row per family, candidates first: verifying three variants of the same
    # template tells you nothing about the rest of the book.
    best: List[Dict[str, Any]] = []
    seen: set = set()
    for row in report.read_order(board.get("rows", [])):
        if row["template"] in seen:
            continue
        seen.add(row["template"])
        best.append(row)
    out = []
    for row in best[:top]:
        name = row["template"]
        sell_family = name in SELL_PREMIUM
        min_trades = 60 if sell_family else judge.MIN_TRADES
        min_holdout = 15 if sell_family else judge.MIN_HOLDOUT_TRADES
        trades = engine.backtest(symbol, sessions, name, row["params"], ctx)
        real_trades = [t for t in trades if t.get("priced") == "real"]
        verdict = judge.evaluate(real_trades, min_trades=min_trades,
                                 min_holdout=min_holdout)
        stressed = engine.backtest(symbol, sessions, name, row["params"],
                                   stress_ctx)
        stress = judge.evaluate(stressed, min_trades=min_trades,
                                min_holdout=min_holdout)
        out.append({"template": name, "params": row["params"],
                    "sweep_score": row["score"], "verdict": verdict["verdict"],
                    "stats": verdict["stats"], "holdout": verdict["holdout"],
                    "trades": verdict["trades"],
                    "priced_real": len(real_trades),
                    "priced_model": len(trades) - len(real_trades),
                    "stress": {"verdict": stress["verdict"],
                               "expectancy_r": stress["stats"]["expectancy_r"],
                               "profit_factor": stress["stats"]["profit_factor"],
                               "trades": stress["trades"]}})
    board["verified"] = {"generated": datetime.now().astimezone().isoformat(
        timespec="seconds"), "symbol": symbol, "sessions": meta["sessions"],
        "real_days": len(ctx.real_expiries or {}),
        "rows": out}
    report.write(board, LEADER)
    LEADER_MD.write_text(report.markdown(board), encoding="utf-8")
    return board["verified"]


# --------------------------------------------------------------------- digest
def digest() -> str:
    board = report.load(LEADER)
    if not board:
        return ("no leaderboard yet. Run: python -m research_lab sweep "
                "--symbol NIFTY --templates orb --configs 200")
    return report.digest(board)
