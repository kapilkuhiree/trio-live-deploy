"""Research-only: build and validate an intraday option strategy that is NOT ORB.

Data: ``output/expiry_study/nifty_5m_2019_2026.pkl`` (NIFTY 5-minute index
bars, 2019-01-01 .. 2026-11-19, ~1,950 sessions).

Method:
* Signals come from completed 5-minute bars only; entry is the next bar open.
* Option leg is ATM (strike step 50, lot 65) priced with Black-Scholes at the
  actual calendar DTE to the next weekly expiry (0.5-day floor), IV 14%.
* Sizing is risk-normalised: max loss per trade ~Rs 7,000 / 0.7% of Rs 10L.
* Costs: same model as the ORB harness (brokerage, STT, exchange, GST, stamp,
  SEBI, one tick of slippage per side).
* The parameter grid is scored on TRAIN only (2019-01-01 .. 2024-12-31); the
  TEST window (2025-01-01 .. 2026-11-19) is printed but never used to pick.

Families tested (all flat by 15:10, no overnight risk):
  MOR    mean reversion: fade a stretched move away from session VWAP
  FBO    failed-breakout fade: break the 09:15-09:30 range, close back inside
  GAP    gap fade: fade a >threshold opening gap toward the previous close
  PULL   trend pullback: EMA20/50 trend with a pullback into EMA20
  LATE   late-session fade of the day's extreme

Usage:
    python scripts/research_own_strategy.py            # full grid + report
    python scripts/research_own_strategy.py --quick    # smaller grid
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from src.options_pricing import bs_price  # noqa: E402

CACHE = ROOT / "output" / "expiry_study" / "nifty_5m_2019_2026.pkl"
TRAIN_END = date(2024, 12, 31)
LOT = 65
STEP = 50
IV = 0.14
RISK_BUDGET = 7_000.0          # ~0.7% of Rs 10L
MAX_PREMIUM = 18_000.0
GATE_MIN = 30                  # 09:45
CUTOFF_MIN = 315               # 14:30
FLAT_MIN = 355                 # 15:10
COOLDOWN = 300                 # loss-only 300s
MAX_DAILY = 2
EXPIRY_SWITCH = date(2025, 9, 1)   # NSE: Thursday -> Tuesday weekly expiry


# ---------------------------------------------------------------------------
# Data + indicators
# ---------------------------------------------------------------------------

def load_frame() -> pd.DataFrame:
    frame = pd.read_pickle(CACHE)
    if frame.index.tz is None:
        frame.index = frame.index.tz_localize("Asia/Kolkata")
    return frame.sort_index()


def session_list(frame: pd.DataFrame) -> List[date]:
    counts = frame.groupby(frame.index.date).size()
    return sorted(d for d, n in counts.items() if n >= 60)


def expiry_dates(sessions: Sequence[date]) -> List[date]:
    """Traded weekly expiries, holiday-shifted, Thursday->Tuesday in Sep 2025."""
    session_set = set(sessions)
    out: List[date] = []
    worst = max(sessions)
    cursor = min(sessions)
    while cursor <= worst:
        weekday = 1 if cursor >= EXPIRY_SWITCH else 3
        if cursor.weekday() == weekday:
            for back in range(0, 6):
                cand = cursor - timedelta(days=back)
                if cand in session_set:
                    if not out or out[-1] != cand:
                        out.append(cand)
                    break
        cursor += timedelta(days=1)
    return out


def dte_for(day: date, expiries: Sequence[date]) -> float:
    for exp in expiries:
        if exp >= day:
            return max(float((exp - day).days), 0.5)
    return 3.0


def indicators(frame: pd.DataFrame) -> Dict[str, np.ndarray]:
    close = frame["Close"].to_numpy(dtype=float)
    high = frame["High"].to_numpy(dtype=float)
    low = frame["Low"].to_numpy(dtype=float)
    open_ = frame["Open"].to_numpy(dtype=float)
    typical = (high + low + close) / 3.0

    # ATR(14) Wilder on 5m bars.
    n = len(close)
    tr = np.zeros(n)
    tr[0] = high[0] - low[0]
    for i in range(1, n):
        tr[i] = max(high[i] - low[i], abs(high[i] - close[i - 1]),
                    abs(low[i] - close[i - 1]))
    atr = np.full(n, np.nan)
    period = 14
    if n > period:
        atr[period - 1] = tr[:period].mean()
        for i in range(period, n):
            atr[i] = (atr[i - 1] * (period - 1) + tr[i]) / period

    # RSI(14) Wilder.
    delta = np.diff(close, prepend=close[0])
    gain = np.where(delta > 0, delta, 0.0)
    loss = np.where(delta < 0, -delta, 0.0)
    rsi = np.full(n, np.nan)
    if n > period:
        ag = gain[1:period + 1].mean()
        al = loss[1:period + 1].mean()
        rsi[period] = 100.0 if al == 0 else 100 - 100 / (1 + ag / al)
        for i in range(period + 1, n):
            ag = (ag * (period - 1) + gain[i]) / period
            al = (al * (period - 1) + loss[i]) / period
            rsi[i] = 100.0 if al == 0 else 100 - 100 / (1 + ag / al)

    def ema(values: np.ndarray, span: int) -> np.ndarray:
        out = np.full(len(values), np.nan)
        alpha = 2.0 / (span + 1.0)
        acc = None
        for i, v in enumerate(values):
            acc = v if acc is None else acc + alpha * (v - acc)
            out[i] = acc
        return out

    return {
        "open": open_, "high": high, "low": low, "close": close,
        "typical": typical, "atr": atr, "rsi": rsi,
        "ema20": ema(close, 20), "ema50": ema(close, 50),
    }


def build_sessions(frame: pd.DataFrame) -> List[Dict[str, Any]]:
    ind = indicators(frame)
    sessions = session_list(frame)
    expiries = expiry_dates(sessions)
    positions: Dict[date, int] = {}
    for i, d in enumerate(frame.index.date):
        positions.setdefault(d, i)
    dates = frame.index.date
    idx = frame.index

    # Cumulative volume-less VWAP per session (equal-weight typical price),
    # matching the repo's index fallback.
    vwap = np.full(len(frame), np.nan)
    cum_sum = 0.0
    count = 0
    prev_day = None
    for i, day in enumerate(dates):
        if day != prev_day:
            cum_sum, count = 0.0, 0
            prev_day = day
        cum_sum += ind["typical"][i]
        count += 1
        vwap[i] = cum_sum / count
    ind["vwap"] = vwap

    out: List[Dict[str, Any]] = []
    prev_close: Optional[float] = None
    for day in sessions:
        start = positions[day]
        mask = dates == day
        count_bars = int(mask.sum())
        sl = slice(start, start + count_bars)
        times = np.array([(ts.hour * 60 + ts.minute) - (9 * 60 + 15) for ts in idx[sl]])
        sess = {k: ind[k][sl] for k in
                ("open", "high", "low", "close", "vwap", "atr", "rsi",
                 "ema20", "ema50")}
        sess["day"] = day.isoformat()
        sess["day_obj"] = day
        sess["times"] = times
        sess["dte"] = dte_for(day, expiries)
        sess["prev_close"] = prev_close
        # ORB from the first three bars (09:15-09:29).
        if count_bars >= 3:
            sess["orb_high"] = float(np.max(sess["high"][:3]))
            sess["orb_low"] = float(np.min(sess["low"][:3]))
            orb_atr = float("nan")
            atr_arr = sess["atr"]
            if count_bars > 4 and np.isfinite(atr_arr[4]):
                orb_atr = float(atr_arr[4])
            else:
                known = atr_arr[np.isfinite(atr_arr)]
                if known.size:
                    orb_atr = float(known[-1])
            sess["orb_atr"] = orb_atr
        else:
            sess["orb_high"] = sess["orb_low"] = float("nan")
            sess["orb_atr"] = float("nan")
        sess["gap_pct"] = (float(sess["open"][0]) / prev_close - 1.0) * 100.0 \
            if prev_close else 0.0
        prev_close = float(sess["close"][-1])
        out.append(sess)
    return out


# ---------------------------------------------------------------------------
# Pricing/sizing
# ---------------------------------------------------------------------------

def option_price(spot: float, strike: float, kind: str, dte: float) -> float:
    t = max(dte, 0.5) / 365.0
    return bs_price(spot, strike, t, IV, kind)


def lots_for(premium: float, stop_frac: float) -> int:
    risk_per_lot = premium * stop_frac * LOT
    if risk_per_lot <= 0:
        return 0
    by_risk = int(RISK_BUDGET / risk_per_lot)
    by_premium = int(MAX_PREMIUM / (premium * LOT)) if premium > 0 else 0
    return max(0, min(by_risk, by_premium))


def costs(entry_prem: float, exit_prem: float, lots: int) -> float:
    qty = LOT * lots
    buy_value, sell_value = entry_prem * qty, exit_prem * qty
    turnover = buy_value + sell_value
    brokerage = 40.0
    stt = 0.001 * sell_value
    exchange = 0.0003503 * turnover
    sebi = 0.000001 * turnover
    gst = 0.18 * (brokerage + exchange + sebi)
    stamp = 0.00003 * buy_value
    slippage = 0.05 * qty * 2.0
    return brokerage + stt + exchange + sebi + gst + stamp + slippage


# ---------------------------------------------------------------------------
# Signal families: return {bar_index: "CE"/"PE"} per session
# ---------------------------------------------------------------------------

def signals_mor(sess: Dict[str, Any], p: Dict[str, Any]) -> Dict[int, str]:
    out: Dict[int, str] = {}
    c, o = sess["close"], sess["open"]
    vwap, atr, rsi = sess["vwap"], sess["atr"], sess["rsi"]
    k = p["k"]
    lo, hi = p.get("rsi_lo", 0.0), p.get("rsi_hi", 100.0)
    for i in range(20, len(c)):
        if not (GATE_MIN <= sess["times"][i] <= CUTOFF_MIN):
            continue
        if np.isnan(atr[i]) or atr[i] <= 0 or np.isnan(rsi[i]):
            continue
        stretch = c[i] - vwap[i]
        oversold = rsi[i] <= lo if lo > 0 else True
        overbought = rsi[i] >= hi if hi < 100 else True
        if (stretch <= -k * atr[i] and c[i] > o[i] and oversold):
            out[i] = "CE"
        elif (stretch >= k * atr[i] and c[i] < o[i] and overbought):
            out[i] = "PE"
    return out


def signals_fbo(sess: Dict[str, Any], p: Dict[str, Any]) -> Dict[int, str]:
    """Fade a failed opening-range breakout.

    CE: price pokes below the ORB low and closes back above it (failed break).
    PE: price pokes above the ORB high and closes back below it.
    Optional filters: rejection depth in ATR, opening-range width in ATR, and
    VWAP alignment (``mean_rev`` = still stretched away from VWAP).
    """
    out: Dict[int, str] = {}
    hi, lo = sess["orb_high"], sess["orb_low"]
    if not (np.isfinite(hi) and np.isfinite(lo)):
        return out
    c, h, l = sess["close"], sess["high"], sess["low"]
    atr = sess["atr"]
    vwap = sess["vwap"]
    buf = p.get("buffer_atr", 0.0)
    reject = p.get("reject_atr", 0.0)
    end_min = p.get("end_min", CUTOFF_MIN)
    width_min = p.get("width_min")
    width_max = p.get("width_max")
    vwap_mode = p.get("vwap_mode")
    if (width_min or width_max) and np.isfinite(sess.get("orb_atr", np.nan)):
        width = (hi - lo) / sess["orb_atr"]
        if width_min is not None and width < width_min:
            return out
        if width_max is not None and width > width_max:
            return out
    used = set()
    for i in range(5, len(c)):
        if not (GATE_MIN <= sess["times"][i] <= end_min):
            continue
        if np.isnan(atr[i]):
            continue
        if "CE" not in used and l[i] < lo - buf * atr[i] \
                and c[i] > lo + reject * atr[i]:
            if vwap_mode == "mean_rev" and c[i] >= vwap[i]:
                continue
            out[i] = "CE"
            used.add("CE")
        elif "PE" not in used and h[i] > hi + buf * atr[i] \
                and c[i] < hi - reject * atr[i]:
            if vwap_mode == "mean_rev" and c[i] <= vwap[i]:
                continue
            out[i] = "PE"
            used.add("PE")
    return out


def signals_rrf(sess: Dict[str, Any], p: Dict[str, Any]) -> Dict[int, str]:
    """ORB-free range fade: fade a failed break of the rolling N-bar extreme."""
    out: Dict[int, str] = {}
    c, h, l = sess["close"], sess["high"], sess["low"]
    atr = sess["atr"]
    window = int(p.get("window", 20))
    reject = p.get("reject_atr", 0.0)
    used = set()
    for i in range(window + 5, len(c)):
        if not (GATE_MIN <= sess["times"][i] <= CUTOFF_MIN):
            continue
        if np.isnan(atr[i]):
            continue
        prior_high = float(np.max(h[i - window:i]))
        prior_low = float(np.min(l[i - window:i]))
        if "CE" not in used and l[i] < prior_low and c[i] > prior_low + reject * atr[i]:
            out[i] = "CE"
            used.add("CE")
        elif "PE" not in used and h[i] > prior_high and c[i] < prior_high - reject * atr[i]:
            out[i] = "PE"
            used.add("PE")
    return out


def signals_orb(sess: Dict[str, Any], p: Dict[str, Any]) -> Dict[int, str]:
    """The live ORB rule, re-implemented on the same arrays for comparison."""
    out: Dict[int, str] = {}
    hi, lo = sess["orb_high"], sess["orb_low"]
    if not (np.isfinite(hi) and np.isfinite(lo)):
        return out
    c, vwap = sess["close"], sess["vwap"]
    need = p.get("confirm", 2)
    up = down = 0
    for i in range(3, len(c)):
        if c[i] > hi and c[i] > vwap[i]:
            up += 1
            down = 0
        elif c[i] < lo and c[i] < vwap[i]:
            down += 1
            up = 0
        else:
            up = down = 0
        if up >= need:
            out[i] = "CE"
            up = 0          # only a fresh two-close sequence re-arms
        elif down >= need:
            out[i] = "PE"
            down = 0
    return out


def signals_gap(sess: Dict[str, Any], p: Dict[str, Any]) -> Dict[int, str]:
    """Fade the opening gap: gap down -> CE, gap up -> PE at a fixed time."""
    gap = sess["gap_pct"]
    if abs(gap) < p["gap_pct"]:
        return {}
    gap_max = p.get("gap_max")
    if gap_max is not None and abs(gap) > gap_max:
        return {}
    kind = "CE" if gap < 0 else "PE"     # fade the gap
    entry_min = int(p.get("entry_min", GATE_MIN))
    confirm = bool(p.get("confirm", False))
    for i, t in enumerate(sess["times"]):
        if t >= entry_min:
            if confirm:
                # only take it once the first bars already lean back into the gap
                if kind == "CE" and not sess["close"][i] > sess["open"][i]:
                    return {}
                if kind == "PE" and not sess["close"][i] < sess["open"][i]:
                    return {}
            return {i: kind}
    return {}


def signals_pull(sess: Dict[str, Any], p: Dict[str, Any]) -> Dict[int, str]:
    out: Dict[int, str] = {}
    c, o = sess["close"], sess["open"]
    e20, e50, rsi, atr = sess["ema20"], sess["ema50"], sess["rsi"], sess["atr"]
    for i in range(55, len(c)):
        if not (GATE_MIN <= sess["times"][i] <= CUTOFF_MIN):
            continue
        if np.isnan(e20[i]) or np.isnan(e50[i]) or np.isnan(atr[i]):
            continue
        if e20[i] > e50[i] and c[i] > o[i] and c[i] >= e20[i] - 0.1 * atr[i] \
                and c[i] <= e20[i] + p["band"] * atr[i] and rsi[i] > 50:
            out[i] = "CE"
        elif e20[i] < e50[i] and c[i] < o[i] and c[i] <= e20[i] + 0.1 * atr[i] \
                and c[i] >= e20[i] - p["band"] * atr[i] and rsi[i] < 50:
            out[i] = "PE"
    return out


def signals_late(sess: Dict[str, Any], p: Dict[str, Any]) -> Dict[int, str]:
    """Fade exhaustion: after a big one-way day, take the first reversal bar."""
    out: Dict[int, str] = {}
    c, o, h, l = sess["close"], sess["open"], sess["high"], sess["low"]
    atr = sess["atr"]
    start = p.get("start_min", 210)      # 12:45
    for i in range(5, len(c)):
        t = sess["times"][i]
        if not (start <= t <= CUTOFF_MIN):
            continue
        if np.isnan(atr[i]) or atr[i] <= 0:
            continue
        run_up = c[i] - float(np.min(l[:i + 1]))
        run_down = float(np.max(h[:i + 1])) - c[i]
        if run_up >= p["ext"] * atr[i] and c[i] < o[i]:
            out[i] = "PE"
        elif run_down >= p["ext"] * atr[i] and c[i] > o[i]:
            out[i] = "CE"
    return out


# ---------------------------------------------------------------------------
# Simulation
# ---------------------------------------------------------------------------

def simulate(
    sessions: Sequence[Dict[str, Any]],
    signal_fn: Callable[[Dict[str, Any], Dict[str, Any]], Dict[int, str]],
    params: Dict[str, Any],
    *,
    stop_frac: float,
    target_frac: Optional[float],
    max_hold: int,
    vwap_exit: bool = False,
    max_daily: int = MAX_DAILY,
    block_after_loss: bool = False,
    label: str = "",
) -> List[Dict[str, Any]]:
    trades: List[Dict[str, Any]] = []
    for sess in sessions:
        sig = signal_fn(sess, params)
        if not sig:
            continue
        c = sess["close"]
        o = sess["open"]
        times = sess["times"]
        dte = sess["dte"]
        n = len(c)
        open_trade: Optional[Dict[str, Any]] = None
        entries = 0
        day_had_loss = False
        last_exit_min: Optional[int] = None
        last_pnl = 0.0

        for i in range(n):
            t = int(times[i])
            if open_trade is not None:
                exit_prem = option_price(c[i], open_trade["strike"],
                                         open_trade["kind"], dte)
                reason = None
                if exit_prem <= open_trade["stop_prem"]:
                    reason = "stop"
                elif target_frac and exit_prem >= open_trade["target_prem"]:
                    reason = "target"
                elif vwap_exit and (
                    (open_trade["kind"] == "CE" and c[i] >= sess["vwap"][i])
                    or (open_trade["kind"] == "PE" and c[i] <= sess["vwap"][i])
                ):
                    reason = "vwap"
                elif i - open_trade["entry_idx"] >= max_hold:
                    reason = "time"
                elif t >= FLAT_MIN:
                    reason = "flat"
                if reason:
                    qty = LOT * open_trade["lots"]
                    gross = (exit_prem - open_trade["entry_prem"]) * qty
                    cost = costs(open_trade["entry_prem"], exit_prem,
                                 open_trade["lots"])
                    pnl = gross - cost
                    trades.append({
                        **{k: open_trade[k] for k in
                           ("day", "kind", "strike", "lots", "qty",
                            "entry_ts", "entry_prem", "reason_extra")},
                        "entry_idx": open_trade["entry_idx"],
                        "exit_ts": f"{sess['day']}T{t//60+9:02d}:{t%60:02d}",
                        "exit_prem": round(exit_prem, 2),
                        "gross_pnl": round(gross, 2),
                        "costs": round(cost, 2),
                        "pnl": round(pnl, 2),
                        "reason": reason,
                        "strategy": label,
                    })
                    last_exit_min = t
                    last_pnl = pnl
                    day_had_loss = day_had_loss or pnl < 0
                    open_trade = None
                continue

            if t < GATE_MIN or t > CUTOFF_MIN or entries >= max_daily:
                continue
            if block_after_loss and day_had_loss:
                continue
            kind = sig.get(i)
            if kind not in {"CE", "PE"}:
                continue
            if i + 1 >= n:
                continue
            if last_exit_min is not None and last_pnl < 0 \
                    and (times[i + 1] - last_exit_min) * 60 < COOLDOWN:
                continue
            spot = float(o[i + 1])
            if spot <= 0:
                continue
            strike = round(spot / STEP) * STEP
            entry_prem = option_price(spot, strike, kind, dte)
            lots = lots_for(entry_prem, stop_frac)
            if entry_prem <= 0 or lots <= 0:
                continue
            open_trade = {
                "day": sess["day"], "kind": kind, "strike": strike,
                "lots": lots, "qty": LOT * lots,
                "entry_prem": round(entry_prem, 2),
                "stop_prem": entry_prem * (1 - stop_frac),
                "target_prem": entry_prem * (1 + target_frac) if target_frac else None,
                "entry_idx": i + 1,
                "entry_ts": f"{sess['day']}T{int(times[i+1])//60+9:02d}:{int(times[i+1])%60:02d}",
                "reason_extra": "",
            }
            entries += 1
        if open_trade is not None:
            i = n - 1
            exit_prem = option_price(c[i], open_trade["strike"],
                                     open_trade["kind"], dte)
            qty = LOT * open_trade["lots"]
            gross = (exit_prem - open_trade["entry_prem"]) * qty
            cost = costs(open_trade["entry_prem"], exit_prem, open_trade["lots"])
            trades.append({
                **{k: open_trade[k] for k in
                   ("day", "kind", "strike", "lots", "qty", "entry_ts",
                    "entry_prem", "reason_extra")},
                "exit_ts": f"{sess['day']}T{int(times[-1])//60+9:02d}:{int(times[-1])%60:02d}",
                "exit_prem": round(exit_prem, 2),
                "gross_pnl": round(gross, 2),
                "costs": round(cost, 2),
                "pnl": round(gross - cost, 2),
                "reason": "eod",
                "strategy": label,
            })
    return trades


def stats(trades: Sequence[Dict[str, Any]], label: str) -> Dict[str, Any]:
    n = len(trades)
    if not n:
        return {"label": label, "trades": 0, "win_rate": 0.0, "net": 0.0,
                "profit_factor": 0.0, "max_dd": 0.0, "avg": 0.0, "t_stat": 0.0,
                "win_days": 0, "sessions": 0, "costs": 0.0}
    wins = [t for t in trades if t["pnl"] > 0]
    losses = [t for t in trades if t["pnl"] <= 0]
    gw = sum(t["pnl"] for t in wins)
    gl = -sum(t["pnl"] for t in losses)
    ordered = sorted(trades, key=lambda t: t["exit_ts"])
    cum = peak = dd = 0.0
    for t in ordered:
        cum += t["pnl"]
        peak = max(peak, cum)
        dd = min(dd, cum - peak)
    pnls = [t["pnl"] for t in trades]
    mean = sum(pnls) / n
    var = sum((p - mean) ** 2 for p in pnls) / (n - 1) if n > 1 else 0.0
    std = var ** 0.5
    by_day: Dict[str, float] = defaultdict(float)
    for t in trades:
        by_day[t["day"]] += t["pnl"]
    return {
        "label": label, "trades": n,
        "win_rate": len(wins) / n * 100.0,
        "net": round(sum(pnls), 2),
        "profit_factor": (gw / gl) if gl else float("inf"),
        "max_dd": round(dd, 2),
        "avg": round(mean, 2),
        "t_stat": round(mean / (std / (n ** 0.5)), 2) if n > 1 and std else 0.0,
        "win_days": sum(1 for v in by_day.values() if v > 0),
        "sessions": len(by_day),
        "costs": round(sum(t["costs"] for t in trades), 2),
    }


def split(trades: Sequence[Dict[str, Any]], end: date) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    train = [t for t in trades if date.fromisoformat(t["day"]) <= end]
    test = [t for t in trades if date.fromisoformat(t["day"]) > end]
    return train, test


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--quick", action="store_true")
    args = ap.parse_args()

    frame = load_frame()
    sessions = build_sessions(frame)
    print(f"bars={len(frame)} sessions={len(sessions)} "
          f"{sessions[0]['day']} .. {sessions[-1]['day']}")

    grid: Dict[str, List[Tuple[Callable, Dict[str, Any], Dict[str, Any]]]] = {}

    k_grid = (1.5, 2.0) if args.quick else (1.0, 1.5, 2.0, 2.5)
    mor = []
    for k in k_grid:
        for rsi in (0.0, 40.0):
            for stop, target in ((0.20, 0.30), (0.15, None)):
                for hold, vw in ((6, True), (12, False)):
                    mor.append((
                        signals_mor,
                        {"k": k, "rsi_lo": rsi, "rsi_hi": 100 - rsi},
                        dict(stop_frac=stop, target_frac=target, max_hold=hold,
                             vwap_exit=vw, label=f"MOR k={k} rsi={rsi:g} "
                             f"stop={stop:g} tgt={target} hold={hold} vwap={vw}"),
                    ))
    grid["MOR"] = mor

    fbo = []
    exits_fbo = (
        (0.20, 0.30), (0.25, 0.35), (0.30, 0.20), (0.35, 0.20),
        (0.30, 0.25), (0.25, 0.20), (0.40, 0.25), (0.25, None),
    )
    for stop, target in exits_fbo:
        for hold in (6, 12):
            for reject in (0.0, 0.15):
                if args.quick and (hold != 12 or reject != 0.0):
                    continue
                fbo.append((
                    signals_fbo,
                    {"buffer_atr": 0.0, "reject_atr": reject},
                    dict(stop_frac=stop, target_frac=target, max_hold=hold,
                         vwap_exit=target is None,
                         label=f"FBO rej={reject:g} stop={stop:g} "
                               f"tgt={target} hold={hold}"),
                ))
    grid["FBO"] = fbo

    orb = []
    for stop, target in ((0.20, 0.30), (0.25, 0.35), (0.30, 0.20), (0.20, None)):
        orb.append((
            signals_orb, {"confirm": 2},
            dict(stop_frac=stop, target_frac=target, max_hold=12,
                 vwap_exit=target is None,
                 label=f"ORB stop={stop:g} tgt={target} hold=12"),
        ))
    grid["ORB"] = orb

    fbo2 = []
    for stop, target in ((0.35, 0.20), (0.40, 0.25)):
        for hold in (12,):
            for end_min in (180, CUTOFF_MIN):
                for width in (None, (0.8, 3.0)):
                    for vwap_mode in (None, "mean_rev"):
                        for max_daily, block in ((2, False), (2, True), (1, False)):
                            label = (f"FBO2 stop={stop:g} tgt={target:g} "
                                     f"end={end_min} width={width} "
                                     f"vwap={vwap_mode} n/day={max_daily} "
                                     f"blockLoss={block}")
                            p = {"buffer_atr": 0.0, "reject_atr": 0.0,
                                 "end_min": end_min, "vwap_mode": vwap_mode}
                            if width:
                                p["width_min"], p["width_max"] = width
                            fbo2.append((
                                signals_fbo, p,
                                dict(stop_frac=stop, target_frac=target,
                                     max_hold=hold, max_daily=max_daily,
                                     block_after_loss=block, label=label),
                            ))
    grid["FBO2"] = fbo2
    rrf = []
    for window in (12, 20):
        for stop, target in ((0.35, 0.20), (0.40, 0.25)):
            for block in (False, True):
                rrf.append((
                    signals_rrf, {"window": window, "reject_atr": 0.0},
                    dict(stop_frac=stop, target_frac=target, max_hold=12,
                         block_after_loss=block,
                         label=f"RRF win={window} stop={stop:g} tgt={target:g} "
                               f"blockLoss={block}"),
                ))
    grid["RRF"] = rrf

    gap = []
    g_exits = (
        (0.20, 0.30, 30, False),
        (0.15, None, 30, True),
        (0.25, 0.20, 24, False),
        (0.30, 0.15, 24, False),
        (0.20, None, 12, True),
        (0.20, 0.25, 12, False),
    )
    for g in (0.20, 0.30, 0.40, 0.50):
        for entry_min in (15, GATE_MIN):
            for confirm in (False, True):
                for stop, target, hold, vw in g_exits:
                    gap.append((
                        signals_gap,
                        {"gap_pct": g, "entry_min": entry_min,
                         "confirm": confirm},
                        dict(stop_frac=stop, target_frac=target,
                             max_hold=hold, vwap_exit=vw,
                             label=f"GAP gap={g:g}% entry={entry_min} "
                                   f"confirm={confirm} stop={stop:g} "
                                   f"tgt={target} hold={hold} vwap={vw}"),
                    ))
    grid["GAP"] = gap

    pull = []
    for band in (0.20, 0.40):
        for stop, target in ((0.20, 0.30), (0.25, 0.50)):
            pull.append((
                signals_pull, {"band": band},
                dict(stop_frac=stop, target_frac=target, max_hold=18,
                     label=f"PULL band={band:g} stop={stop:g} tgt={target}"),
            ))
    grid["PULL"] = pull

    late = []
    for ext in (2.0, 3.0):
        for stop, target in ((0.20, 0.30), (0.15, None)):
            late.append((
                signals_late, {"ext": ext, "start_min": 210},
                dict(stop_frac=stop, target_frac=target, max_hold=18,
                     vwap_exit=target is None,
                     label=f"LATE ext={ext:g} stop={stop:g} tgt={target}"),
            ))
    grid["LATE"] = late

    all_results: List[Dict[str, Any]] = []
    best_by_family: Dict[str, Dict[str, Any]] = {}
    for family, variants in grid.items():
        for fn, params, kw in variants:
            label = kw.pop("label")
            trades = simulate(sessions, fn, params, **kw, label=label)
            if not trades:
                continue
            tr, te = split(trades, TRAIN_END)
            row = {
                "family": family, "label": label,
                "train": stats(tr, label), "test": stats(te, label),
                "full": stats(trades, label),
                "trades": trades,
            }
            all_results.append(row)
        fam_rows = [r for r in all_results if r["family"] == family]
        if fam_rows:
            best_by_family[family] = max(
                fam_rows,
                key=lambda r: (r["train"]["profit_factor"]
                               if r["train"]["trades"] >= 100 else 0.0,
                               r["train"]["win_rate"]))
        print(f"{family:<6} variants={len(variants):>3} "
              f"best_train={best_by_family.get(family, {}).get('label', '-')}")

    def line(s: Dict[str, Any]) -> str:
        pf = "inf" if s["profit_factor"] == float("inf") else f"{s['profit_factor']:.2f}"
        return (f"{s['trades']:>5}{s['win_rate']:>7.1f}%{s['net']:>11,.0f}"
                f"{pf:>7}{s['max_dd']:>11,.0f}{s['avg']:>8,.0f}")

    header = (f"{'Variant':<44}{'n':>5}{'win%':>8}{'net':>11}{'PF':>7}"
              f"{'MaxDD':>11}{'avg':>8}")
    print("\nBEST PER FAMILY (chosen on TRAIN 2019-2024)")
    print(header)
    print("-" * len(header))
    for family, best in best_by_family.items():
        print(f"{'TRAIN ' + best['label']:<44}{line(best['train'])}")
        print(f"{'TEST  ' + best['label']:<44}{line(best['test'])}")

    # Ranking on train only, with a trade-count floor.
    eligible = [r for r in all_results
                if r["train"]["trades"] >= 100 and r["test"]["trades"] >= 20]
    eligible.sort(key=lambda r: -r["train"]["profit_factor"])
    print("\nTOP 10 BY TRAIN PF (n>=100 train, n>=20 test)")
    print(header)
    print("-" * len(header))
    for r in eligible[:10]:
        print(f"{r['label']:<44}{line(r['train'])}")

    print("\nSAME ROWS ON TEST 2025-2026")
    print(header)
    print("-" * len(header))
    for r in eligible[:10]:
        print(f"{r['label']:<44}{line(r['test'])}")

    high_win = [r for r in all_results
                if r["train"]["trades"] >= 100 and r["test"]["trades"] >= 20
                and r["train"]["profit_factor"] >= 1.20]
    high_win.sort(key=lambda r: -r["train"]["win_rate"])
    print("\nHIGHEST WIN RATE WITH TRAIN PF >= 1.20")
    print(header)
    print("-" * len(header))
    for r in high_win[:8]:
        print(f"{'TRAIN ' + r['label']:<44}{line(r['train'])}")
        print(f"{'TEST  ' + r['label']:<44}{line(r['test'])}")

    artifact = {
        "data": {"sessions": len(sessions), "bars": len(frame),
                 "start": sessions[0]["day"], "end": sessions[-1]["day"]},
        "train_end": str(TRAIN_END),
        "model": {"lot": LOT, "step": STEP, "iv": IV,
                  "risk_budget": RISK_BUDGET, "max_premium": MAX_PREMIUM,
                  "gate_min": GATE_MIN, "cutoff_min": CUTOFF_MIN,
                  "flat_min": FLAT_MIN, "cooldown": COOLDOWN,
                  "max_daily": MAX_DAILY},
        "results": [{k: v for k, v in r.items() if k != "trades"}
                    for r in all_results],
        "top_by_train_pf": [
            {"label": r["label"], "train": r["train"], "test": r["test"]}
            for r in eligible[:10]
        ],
    }
    out = ROOT / "output" / "own_strategy_research_20261204.json"
    out.write_text(json.dumps(artifact, indent=2, default=str), encoding="utf-8")
    print(f"\nSaved: {out}")

    # Monthly + yearly stability for the top train-PF variant.
    if eligible:
        top = eligible[0]
        trades = top["trades"]
        monthly: Dict[str, float] = defaultdict(float)
        yearly: Dict[str, float] = defaultdict(float)
        for t in trades:
            monthly[t["day"][:7]] += t["pnl"]
            yearly[t["day"][:4]] += t["pnl"]
        print(f"\nSTABILITY — {top['label']}")
        print("years :", {k: round(v) for k, v in sorted(yearly.items())})
        print("months:", {k: round(v) for k, v in sorted(monthly.items())})
        print("full  :", stats(trades, "full"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
