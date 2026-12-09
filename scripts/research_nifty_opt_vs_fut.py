"""NIFTY-only: the same intraday strategy traded in OPTIONS vs FUTURES.

DATA REALITY
------------
The repo has no NIFTY futures bars and no NIFTY option bars. The only real
price history is the NIFTY *index* 5-minute cache (2019-01-01 .. 2026-11-19).
Both vehicles are therefore modelled from the index, openly:

* FUTURES : price = index. The near-month NIFTY future tracks spot within a few
            points for a whole session, so basis drift is ignored.
* OPTIONS : Black-Scholes ATM weekly, IV 14%, real calendar DTE, with
            **intraday theta** (time burns bar by bar).

EXIT REALISM
------------
Both vehicles use intrabar triggers on each 5-minute bar, which is how stop
orders actually behave:

* FUTURES: index high/low touches a fixed point stop/target set at entry.
* OPTIONS: the option is repriced at the bar's index high and low using that
           bar's remaining time to expiry, then compared with the fixed
           -stop_frac / +target_frac premium levels set at entry.

Futures stops are set to the index distance that a -stop_frac/+target_frac
premium move corresponds to at entry, so the two vehicles are betting on the
same idea with the same starting risk.

Each vehicle runs its own book (own slot accounting, own cooldown), exactly as
it would live. Identical signal function for both.

Usage:
    python scripts/research_nifty_opt_vs_fut.py
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import research_own_strategy as rs  # noqa: E402

LOT = 65
STEP = 50
IV = 0.14
RISK_BUDGET = 7_000.0
MAX_PREMIUM = 18_000.0
GATE_MIN, CUTOFF_MIN, FLAT_MIN = rs.GATE_MIN, rs.CUTOFF_MIN, rs.FLAT_MIN
COOLDOWN = 300
MAX_DAILY = 2
TRAIN_END = rs.TRAIN_END

# NIFTY futures cost model (the repo has none; these are stated explicitly).
FUT_BROKERAGE_PCT = 0.0003
FUT_BROKERAGE_CAP = 20.0
FUT_STT_SELL = 0.000125            # 0.0125% sell side only
FUT_EXCHANGE = 0.0000173
FUT_SEBI = 0.000001
FUT_GST = 0.18
FUT_STAMP_BUY = 0.000002
FUT_SLIP_POINTS = 0.25             # 5 ticks/side, tick = 0.05
MARGIN_PCT = 0.10


# ---------------------------------------------------------------------------
# Pricing
# ---------------------------------------------------------------------------

def bs(spot: float, strike: float, years: float, kind: str) -> float:
    return rs.bs_price(spot, strike, max(years, 1e-6), IV, kind)


def years_left(dte_days: float, minutes_elapsed: float) -> float:
    remaining = max(dte_days - minutes_elapsed / 1440.0, 30.0 / 1440.0)
    return remaining / 365.0


def index_for_premium(spot: float, strike: float, years: float, kind: str,
                      want: float) -> Optional[float]:
    lo, hi = spot * 0.90, spot * 1.10
    f = lambda s: bs(s, strike, years, kind) - want  # noqa: E731
    if f(lo) * f(hi) > 0:
        return None
    for _ in range(80):
        mid = (lo + hi) / 2.0
        if f(lo) * f(mid) <= 0:
            hi = mid
        else:
            lo = mid
        if abs(hi - lo) < 0.005:
            break
    return (lo + hi) / 2.0


# ---------------------------------------------------------------------------
# Costs
# ---------------------------------------------------------------------------

def futures_cost(entry: float, exit_: float, qty: int,
                 slip_points: float = FUT_SLIP_POINTS) -> float:
    buy_value, sell_value = entry * qty, exit_ * qty
    turnover = buy_value + sell_value
    brokerage = 2 * min(FUT_BROKERAGE_PCT * turnover / 2.0, FUT_BROKERAGE_CAP)
    stt = FUT_STT_SELL * sell_value
    exchange = FUT_EXCHANGE * turnover
    sebi = FUT_SEBI * turnover
    gst = FUT_GST * (brokerage + exchange + sebi)
    stamp = FUT_STAMP_BUY * buy_value
    slip = slip_points * qty * 2.0
    return brokerage + stt + exchange + sebi + gst + stamp + slip


# ---------------------------------------------------------------------------
# Trade record
# ---------------------------------------------------------------------------

@dataclass
class Trade:
    day: str
    kind: str
    entry_ts: str
    exit_ts: str
    entry: float
    exit: float
    qty: int
    lots: float
    pnl: float
    reason: str
    risk: float
    vehicle: str
    strategy: str


# ---------------------------------------------------------------------------
# One engine, parameterised by vehicle
# ---------------------------------------------------------------------------

def simulate(sessions: Sequence[Dict[str, Any]],
             signal_fn: Callable[[Dict[str, Any], Dict[str, Any]], Dict[int, str]],
             params: Dict[str, Any],
             *, vehicle: str, stop_frac: float, target_frac: float,
             max_hold: int, label: str) -> List[Trade]:
    out: List[Trade] = []
    for sess in sessions:
        sig = signal_fn(sess, params)
        if not sig:
            continue
        o, h, l, c, times = (sess["open"], sess["high"], sess["low"],
                             sess["close"], sess["times"])
        dte, n = sess["dte"], len(c)
        pos: Optional[Dict[str, Any]] = None
        entries = 0
        last_exit: Optional[int] = None
        last_pnl = 0.0

        for i in range(n):
            t = int(times[i])
            if pos is not None:
                long_ = pos["long"]
                reason = fill = None

                if vehicle == "OPT":
                    yrs = years_left(dte, float(t))
                    p_lo = bs(float(l[i]), pos["strike"], yrs, pos["kind"])
                    p_hi = bs(float(h[i]), pos["strike"], yrs, pos["kind"])
                    worst = p_lo if long_ else p_hi
                    best = p_hi if long_ else p_lo
                    if worst <= pos["stop_prem"]:
                        reason, fill = "stop", pos["stop_prem"]
                    elif best >= pos["target_prem"]:
                        reason, fill = "target", pos["target_prem"]
                else:
                    if long_:
                        if l[i] <= pos["stop"]:
                            reason, fill = "stop", pos["stop"]
                        elif h[i] >= pos["target"]:
                            reason, fill = "target", pos["target"]
                    else:
                        if h[i] >= pos["stop"]:
                            reason, fill = "stop", pos["stop"]
                        elif l[i] <= pos["target"]:
                            reason, fill = "target", pos["target"]

                if reason is None and i - pos["idx"] >= max_hold:
                    reason = "time"
                    fill = (bs(float(c[i]), pos["strike"],
                               years_left(dte, float(t)), pos["kind"])
                            if vehicle == "OPT" else float(c[i]))
                if reason is None and t >= FLAT_MIN:
                    reason = "flat"
                    fill = (bs(float(c[i]), pos["strike"],
                               years_left(dte, float(t)), pos["kind"])
                            if vehicle == "OPT" else float(c[i]))

                if reason:
                    qty = int(LOT * pos["lots"])
                    if vehicle == "OPT":
                        pnl = ((fill - pos["entry"]) * qty
                               - rs.costs(pos["entry"], fill, pos["lots"]))
                    else:
                        side = 1 if long_ else -1
                        pnl = ((fill - pos["entry"]) * qty * side
                               - futures_cost(pos["entry"], fill, qty))
                    out.append(Trade(sess["day"], pos["kind"], pos["ts"],
                                     f"{sess['day']}T{t // 60 + 9:02d}:{t % 60:02d}",
                                     pos["entry"], fill, qty, pos["lots"], pnl,
                                     reason, pos["risk"], vehicle, label))
                    last_exit, last_pnl = t, pnl
                    pos = None
                continue

            if t < GATE_MIN or t > CUTOFF_MIN or entries >= MAX_DAILY:
                continue
            kind = sig.get(i)
            if kind not in {"CE", "PE"} or i + 1 >= n:
                continue
            if last_exit is not None and last_pnl < 0 \
                    and (times[i + 1] - last_exit) * 60 < COOLDOWN:
                continue
            spot = float(o[i + 1])
            if spot <= 0:
                continue
            long_ = kind == "CE"
            strike = round(spot / STEP) * STEP
            yrs = years_left(dte, float(times[i + 1]))
            prem = bs(spot, strike, yrs, kind)
            if prem <= 0:
                continue

            if vehicle == "OPT":
                risk_per_lot = prem * stop_frac * LOT
                by_risk = int(RISK_BUDGET / risk_per_lot) if risk_per_lot > 0 else 0
                by_prem = int(MAX_PREMIUM / (prem * LOT))
                lots = max(0, min(by_risk, by_prem))
                if lots <= 0:
                    continue
                pos = {
                    "kind": kind, "strike": strike, "entry": prem, "lots": lots,
                    "long": long_, "idx": i + 1,
                    "stop_prem": prem * (1 - stop_frac),
                    "target_prem": prem * (1 + target_frac),
                    "risk": risk_per_lot * lots,
                    "ts": f"{sess['day']}T{int(times[i + 1]) // 60 + 9:02d}:"
                          f"{int(times[i + 1]) % 60:02d}",
                }
            else:
                adverse = index_for_premium(spot, strike, yrs, kind,
                                            prem * (1 - stop_frac))
                favourable = index_for_premium(spot, strike, yrs, kind,
                                               prem * (1 + target_frac))
                if adverse is None or favourable is None:
                    continue
                if long_ and not (adverse < spot < favourable):
                    continue
                if not long_ and not (favourable < spot < adverse):
                    continue
                stop_pts = abs(spot - adverse)
                if stop_pts < 1.0:
                    continue
                lots = max(1, int(RISK_BUDGET / (stop_pts * LOT)))
                pos = {
                    "kind": kind, "strike": strike, "entry": spot, "lots": lots,
                    "long": long_, "idx": i + 1,
                    "stop": adverse, "target": favourable,
                    "risk": stop_pts * LOT * lots,
                    "ts": f"{sess['day']}T{int(times[i + 1]) // 60 + 9:02d}:"
                          f"{int(times[i + 1]) % 60:02d}",
                }
            entries += 1

        if pos is not None:
            i = n - 1
            t = int(times[i])
            qty = int(LOT * pos["lots"])
            if vehicle == "OPT":
                fill = bs(float(c[i]), pos["strike"], years_left(dte, t),
                          pos["kind"])
                pnl = ((fill - pos["entry"]) * qty
                       - rs.costs(pos["entry"], fill, pos["lots"]))
            else:
                fill = float(c[i])
                side = 1 if pos["long"] else -1
                pnl = ((fill - pos["entry"]) * qty * side
                       - futures_cost(pos["entry"], fill, qty))
            out.append(Trade(sess["day"], pos["kind"], pos["ts"],
                             f"{sess['day']}T{t // 60 + 9:02d}:{t % 60:02d}",
                             pos["entry"], fill, qty, pos["lots"], pnl, "eod",
                             pos["risk"], vehicle, label))
    return out


# ---------------------------------------------------------------------------
# Stats
# ---------------------------------------------------------------------------

def stats(rows: Sequence[Trade], label: str) -> Dict[str, Any]:
    n = len(rows)
    if not n:
        return {"label": label, "trades": 0, "win_rate": 0.0, "net": 0,
                "profit_factor": 0.0, "max_dd": 0, "avg": 0, "t_stat": 0.0,
                "exp_R": 0.0, "dd_R": 0.0, "avg_risk": 0, "avg_lots": 0}
    pn = [r.pnl for r in rows]
    cum = peak = dd = 0.0
    for r in sorted(rows, key=lambda x: x.exit_ts):
        cum += r.pnl
        peak = max(peak, cum)
        dd = min(dd, cum - peak)
    net = sum(pn)
    wins = [p for p in pn if p > 0]
    losses = [p for p in pn if p <= 0]
    gw, gl = sum(wins), -sum(losses)
    mean = net / n
    var = sum((p - mean) ** 2 for p in pn) / (n - 1) if n > 1 else 0.0
    std = var ** 0.5
    risk = sum(r.risk for r in rows) / n
    return {
        "label": label, "trades": n,
        "win_rate": round(len(wins) / n * 100, 1), "net": round(net),
        "profit_factor": round(gw / gl, 2) if gl else 0.0,
        "max_dd": round(dd), "avg": round(mean),
        "t_stat": round(mean / (std / n ** 0.5), 2) if std else 0.0,
        "exp_R": round(mean / risk, 3) if risk else 0.0,
        "dd_R": round(-dd / risk, 1) if risk else 0.0,
        "avg_risk": round(risk),
        "avg_lots": round(sum(r.lots for r in rows) / n, 2),
    }


HEADER = (f"{'Run':<42}{'n':>5}{'win%':>7}{'net':>12}{'PF':>6}{'MaxDD':>11}"
          f"{'avg':>8}{'risk':>7}{'expR':>7}{'DDR':>6}")


def line(s: Dict[str, Any]) -> str:
    return (f"{s['trades']:>5}{s['win_rate']:>6.1f}%{s['net']:>12,.0f}"
            f"{s['profit_factor']:>6.2f}{s['max_dd']:>11,.0f}{s['avg']:>8,.0f}"
            f"{s['avg_risk']:>7,.0f}{s['exp_R']:>7.3f}{s['dd_R']:>6.1f}")


def year_net(rows: Sequence[Trade]) -> Dict[str, int]:
    y: Dict[str, float] = {}
    for r in rows:
        y[r.day[:4]] = y.get(r.day[:4], 0.0) + r.pnl
    return {k: round(v) for k, v in sorted(y.items())}


def main() -> int:
    rs.SESSIONS = rs.build_sessions(rs.load_frame())
    sessions = rs.SESSIONS
    print(f"NIFTY index 5m: {len(sessions)} sessions  "
          f"{sessions[0]['day']} .. {sessions[-1]['day']}")
    print(f"lot={LOT}  iv={IV:.0%}  risk/trade=Rs{RISK_BUDGET:,.0f}  "
          f"intraday_theta=ON  intrabar_exits=ON  fut_slip={FUT_SLIP_POINTS}pt/side")

    strategies = [
        ("GAP-FADE 0.4% s20 t30 h30", rs.signals_gap,
         {"gap_pct": 0.4, "entry_min": 30, "confirm": True}, 0.20, 0.30, 30),
        ("GAP-FADE 0.3% s20 t30 h30", rs.signals_gap,
         {"gap_pct": 0.3, "entry_min": 30, "confirm": True}, 0.20, 0.30, 30),
        ("ORB 2-close s25 t35 h12", rs.signals_orb,
         {"confirm": 2}, 0.25, 0.35, 12),
    ]

    books: Dict[Tuple[str, str], List[Trade]] = {}
    for label, fn, params, stop, tgt, hold in strategies:
        for veh in ("OPT", "FUT"):
            books[(label, veh)] = simulate(sessions, fn, params, vehicle=veh,
                                           stop_frac=stop, target_frac=tgt,
                                           max_hold=hold, label=label)

    def table(title: str, flt) -> None:
        print(f"\n{title}")
        print(HEADER)
        print("-" * len(HEADER))
        for (label, veh), rows in books.items():
            sub = flt(rows)
            if not sub:
                continue
            name = f"{label} | {'OPTIONS' if veh == 'OPT' else 'FUTURES'}"
            print(f"{name:<42}{line(stats(sub, name))}")

    table("FULL SAMPLE 2019-2026", lambda x: list(x))
    table("TEST 2025-2026 (out of sample)",
          lambda x: [r for r in x if date.fromisoformat(r.day) > TRAIN_END])
    table("TRAIN 2019-2024",
          lambda x: [r for r in x if date.fromisoformat(r.day) <= TRAIN_END])

    print("\nYEARLY NET (Rs)")
    years = sorted({r.day[:4] for rows in books.values() for r in rows})
    for label in [s[0] for s in strategies]:
        print(f"\n{label}")
        print(f"  {'':14}" + "".join(f"{y:>10}" for y in years))
        for veh, nm in (("OPT", "OPTIONS"), ("FUT", "FUTURES")):
            y = year_net(books[(label, veh)])
            print(f"  {nm:14}" + "".join(f"{y.get(k, 0):>10,}" for k in years))

    print("\nEXIT MIX")
    for (label, veh), rows in books.items():
        mix: Dict[str, int] = {}
        for r in rows:
            mix[r.reason] = mix.get(r.reason, 0) + 1
        print(f"{label + ' | ' + veh:<42}"
              + ", ".join(f"{k}={v}" for k, v in sorted(mix.items())))

    print("\nAVERAGE POSITION")
    for (label, veh), rows in books.items():
        if not rows:
            continue
        lots = sum(r.lots for r in rows) / len(rows)
        idx = sum(r.entry for r in rows) / len(rows)
        if veh == "OPT":
            print(f"{label + ' | OPT':<42}lots={lots:>5.2f}  "
                  f"premium_outlay=Rs{idx * LOT * lots:>9,.0f}")
        else:
            notional = idx * LOT * lots
            print(f"{label + ' | FUT':<42}lots={lots:>5.2f}  "
                  f"notional=Rs{notional:>11,.0f}  margin~Rs{notional * MARGIN_PCT:>9,.0f}")

    payload = []
    for (label, veh), rows in books.items():
        payload.append({
            "strategy": label,
            "vehicle": "OPTIONS" if veh == "OPT" else "FUTURES",
            "full": stats(rows, label),
            "train": stats([r for r in rows
                            if date.fromisoformat(r.day) <= TRAIN_END], label),
            "test": stats([r for r in rows
                           if date.fromisoformat(r.day) > TRAIN_END], label),
            "by_year": year_net(rows),
        })
    out = ROOT / "output" / "nifty_opt_vs_fut_20261204.json"
    out.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
    print(f"\nSaved: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
