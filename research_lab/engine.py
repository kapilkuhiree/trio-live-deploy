"""The backtest engine: one config in, a list of trades out.

Design notes that matter for honesty:

* Entries happen on the close of the signal bar, exits on the close of the exit
  bar, except stops/targets, which fill at the level.  Both bars are the same
  5-minute series, so there is no look-ahead: an entry can never use a price
  that printed after the signal.
* When a single bar touches both the stop and the target, the stop is taken.
  That is pessimistic on purpose.
* Options are repriced every time with Black-Scholes at the real spot, so theta
  and gamma are in the result.  Only the implied vol is a model input.
* Costs are the full Indian charge stack on premium turnover, not a flat
  "0.05%".
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from . import blackscholes as bs
from . import options as opt
from .costs import DEFAULT as COSTS
from .templates import TEMPLATES, Entry, Leg, SELL_PREMIUM

HARD_FLAT = "15:10"
SESSION_END = "15:30"


@dataclass
class Session:
    day: date
    dow: int
    t: List[str]
    o: np.ndarray
    h: np.ndarray
    l: np.ndarray
    c: np.ndarray
    atr: np.ndarray
    vwap: np.ndarray
    sigma: np.ndarray
    ema9: np.ndarray
    ema21: np.ndarray
    prev_close: float
    or_high: Dict[int, float]
    or_low: Dict[int, float]
    dte: Optional[int] = None

    @property
    def gap_pct(self) -> float:
        if not self.prev_close:
            return 0.0
        return 100.0 * (self.o[0] - self.prev_close) / self.prev_close


def build_sessions(frame: pd.DataFrame) -> List[Session]:
    """One Session per trading day, indicators precomputed once."""
    out: List[Session] = []
    prev_close = 0.0
    for day, chunk in frame.groupby("date", sort=True):
        chunk = chunk.sort_index()
        if len(chunk) < 20:
            continue
        o = chunk["open"].to_numpy(float)
        h = chunk["high"].to_numpy(float)
        l = chunk["low"].to_numpy(float)
        c = chunk["close"].to_numpy(float)
        vol = chunk["volume"].to_numpy(float) if "volume" in chunk else np.zeros(len(chunk))
        vol = np.nan_to_num(vol, nan=0.0)
        t = [ts.strftime("%H:%M") for ts in chunk.index]

        prev = np.concatenate(([c[0]], c[:-1]))
        tr = np.maximum(h - l, np.maximum(np.abs(h - prev), np.abs(l - prev)))
        atr = pd.Series(tr).rolling(14, min_periods=1).mean().to_numpy()

        typical = (h + l + c) / 3.0
        if vol.sum() > 0:
            cum_v = np.cumsum(vol)
            vwap = np.cumsum(typical * vol) / np.maximum(cum_v, 1e-9)
        else:
            vwap = np.cumsum(typical) / np.arange(1, len(typical) + 1)

        rets = pd.Series(np.log(c / prev)).replace([np.inf, -np.inf], 0.0)
        sd = rets.rolling(20, min_periods=5).std().fillna(rets.expanding().std()).fillna(0.0)
        sigma = np.maximum(sd.to_numpy() * c, 1e-6)

        ema9 = pd.Series(c).ewm(span=9, adjust=False).mean().to_numpy()
        ema21 = pd.Series(c).ewm(span=21, adjust=False).mean().to_numpy()

        or_high, or_low = {}, {}
        for mins in (15, 30, 45, 60):
            end = f"{9 + (15 + mins) // 60:02d}:{(15 + mins) % 60:02d}"
            mask = [i for i, tt in enumerate(t) if tt < end]
            if not mask:
                continue
            or_high[mins] = float(h[mask].max())
            or_low[mins] = float(l[mask].min())

        out.append(Session(day=day, dow=chunk.index[0].weekday(), t=t, o=o, h=h,
                           l=l, c=c, atr=atr, vwap=vwap, sigma=sigma,
                           ema9=ema9, ema21=ema21, prev_close=prev_close,
                           or_high=or_high, or_low=or_low))
        prev_close = float(c[-1])
    return out


@dataclass
class Context:
    """Everything the pricer needs that is shared across configs."""
    symbol: str
    lot: int
    step: float
    calendar: List[date]
    iv_table: Dict[Tuple[str, str], float]
    real: Optional[Dict[Tuple[str, str, float, str, str], float]] = None
    mode: str = "model"            # model | real
    dte_days: int = 1
    weekly_weekday: int = 1        # Tuesday for NSE weeklies in 2026
    cost_mult: float = 1.0         # stress knob: 2.0 doubles every charge
    entry_delay: int = 0           # stress knob: fill N bars after the signal
    # real mode only: listed strikes per (day, expiry) so the pricer can snap
    # onto a contract that actually traded instead of an idealised one.
    listed: Optional[Dict[Tuple[str, str], List[float]]] = None
    # real mode only: which expiries actually have a chain on each day.  The
    # archive is a capture, not an exchange feed, so "the next expiry" often
    # has no candles at all.
    real_expiries: Optional[Dict[str, List[date]]] = None


def _tau(day: date, expiry: date, clock: str) -> float:
    hh, mm = clock.split(":")
    remaining_hours = max(0.05, 15.5 - (int(hh) + int(mm) / 60.0))
    days = (expiry - day).days + remaining_hours / 6.5
    return max(days, 0.05) / 365.0


def _expiry_for(ctx: Context, day: date, sell_premium: bool) -> Optional[date]:
    """Real mode must use the expiry the archive actually holds; model mode uses
    the synthetic weekly calendar so a trade in August is not priced off a
    contract that expires in November."""
    if ctx.mode == "real":
        have = (ctx.real_expiries or {}).get(day.isoformat())
        if not have:
            return None
        nxt = next((e for e in sorted(have) if e >= day), None)
        if nxt is None:
            return None
        # An "expiry day" premium sale priced off a 22-day contract is a
        # different trade, so it is a gap rather than a modelled result.
        if sell_premium and (nxt - day).days > 3:
            return None
        return nxt
    offset = 0 if sell_premium else max(1, ctx.dte_days)
    probe = day + timedelta(days=offset)
    for _ in range(10):
        if probe.weekday() == ctx.weekly_weekday:
            return probe
        probe += timedelta(days=1)
    return None


def _strikes(ctx: Context, day: date, expiry: date, clock: str, spot: float,
             iv: float, legs: Sequence[Leg]) -> List[float]:
    tau = _tau(day, expiry, clock)
    ideal = [bs.strike_for_delta(spot, tau, iv, leg.kind, leg.delta, ctx.step)
             for leg in legs]
    if ctx.mode == "real" and ctx.listed:
        chain = ctx.listed.get((day.isoformat(), expiry.isoformat()))
        if chain:
            return [min(chain, key=lambda k: abs(float(k) - target))
                    for target in ideal]
    return ideal


def _leg_total(ctx: Context, day: date, expiry: date, clock: str, spot: float,
               iv: float, strikes: Sequence[float],
               legs: Sequence[Leg]) -> Tuple[float, List[float]]:
    tau = _tau(day, expiry, clock)
    total, prices = 0.0, []
    for strike, leg in zip(strikes, legs):
        px = max(0.0, bs.price(spot, float(strike), tau, iv, leg.kind))
        prices.append(px)
        total += px * leg.weight
    return total, prices


def _real_price(ctx: Context, day: date, expiry: date, clock: str,
                strike: float, kind: str) -> Optional[float]:
    if not ctx.real:
        return None
    key = (day.isoformat(), expiry.isoformat(), strike, kind, clock)
    return ctx.real.get(key)


def _price_trade(ctx: Context, sess: Session, entry: Entry,
                 exit_i: int, exit_spot: float, exit_reason: str,
                 prem_out_override: Optional[float] = None
                 ) -> Optional[Dict[str, Any]]:
    sell = entry.premium == "sell"
    expiry = _expiry_for(ctx, sess.day, sell)
    if expiry is None:
        return None
    clock_in = sess.t[entry.i]
    spot_in = float(sess.c[entry.i])
    iv = opt.iv_for(ctx.iv_table, ctx.symbol, sess.day)
    strikes = _strikes(ctx, sess.day, expiry, clock_in, spot_in, iv, entry.legs)
    prem_in, legs_in = _leg_total(ctx, sess.day, expiry, clock_in, spot_in,
                                  iv, strikes, entry.legs)
    if prem_in <= 0:
        return None

    clock_out = sess.t[exit_i]
    prem_out, legs_out = _leg_total(ctx, sess.day, expiry, clock_out,
                                    exit_spot, iv, strikes, entry.legs)
    if prem_out_override is not None:
        prem_out = prem_out_override
        legs_out = [prem_out]

    priced = "model"
    if ctx.mode == "real":
        real_in = [_real_price(ctx, sess.day, expiry, clock_in, k, leg.kind)
                   for k, leg in zip(strikes, entry.legs)]
        real_out = [_real_price(ctx, sess.day, expiry, clock_out, k, leg.kind)
                    for k, leg in zip(strikes, entry.legs)]
        if all(v is not None for v in real_in + real_out):
            prem_in = sum(v * leg.weight for v, leg in zip(real_in, entry.legs))
            prem_out = sum(v * leg.weight for v, leg in zip(real_out, entry.legs))
            legs_in, legs_out = list(real_in), list(real_out)
            priced = "real"

    qty = int(ctx.lot)
    gross = ((prem_in - prem_out) if sell else (prem_out - prem_in)) * qty

    charges = 0.0
    for px_in, px_out in zip(legs_in, legs_out):
        if sell:
            px_in, px_out = px_out, px_in
        charges += COSTS.entry_exit(px_in, px_out, ctx.lot)["charges"]
    charges *= ctx.cost_mult
    net = gross - charges

    if sell:
        risk = max(prem_in * entry.stop_frac * qty, 1.0)
    else:
        stop_spot = (spot_in - entry.stop_pts if entry.side == "long"
                     else spot_in + entry.stop_pts)
        stop_prem, _ = _leg_total(ctx, sess.day, expiry, clock_out,
                                  max(stop_spot, 1.0), iv, strikes, entry.legs)
        risk = max((prem_in - stop_prem) * qty, 0.02 * prem_in * qty, 1.0)

    return {
        "date": sess.day.isoformat(),
        "dow": sess.dow,
        "side": entry.side,
        "premium": entry.premium,
        "note": entry.note,
        "entry_clock": clock_in,
        "exit_clock": clock_out,
        "exit_reason": exit_reason,
        "spot_in": round(spot_in, 2),
        "spot_out": round(exit_spot, 2),
        "premium_in": round(prem_in, 2),
        "premium_out": round(prem_out, 2),
        "strike": round(float(np.mean(strikes)), 1),
        "expiry": expiry.isoformat(),
        "dte": (expiry - sess.day).days,
        "iv": round(iv, 4),
        "qty": qty,
        "gross": round(gross, 2),
        "charges": round(charges, 2),
        "net": round(net, 2),
        "risk": round(risk, 2),
        "r": round(net / risk, 4),
        "priced": priced,
    }


def simulate_exit(sess: Session, entry: Entry) -> Tuple[int, float, str]:
    """Walk forward from the entry bar and return (exit_index, spot, reason)."""
    i = entry.i
    if entry.premium == "sell":
        # A short-premium position is managed by the clock and by the premium
        # stop in the pricer, never by an index stop.
        for j in range(i + 1, len(sess.t)):
            if sess.t[j] > HARD_FLAT or sess.t[j] >= entry.exit_clock:
                return j, float(sess.c[j]), "time"
        last = len(sess.t) - 1
        return last, float(sess.c[last]), "session_end"
    stop = (sess.c[i] - entry.stop_pts if entry.side == "long"
            else sess.c[i] + entry.stop_pts)
    target = (sess.c[i] + entry.target_pts if entry.side == "long"
              else sess.c[i] - entry.target_pts)
    be_armed = False
    best = sess.c[i]
    hard_flat_i = None
    for j, clock in enumerate(sess.t):
        if clock > HARD_FLAT:
            hard_flat_i = max(0, j - 1)
            break

    for j in range(i + 1, len(sess.t)):
        clock = sess.t[j]
        if hard_flat_i is not None and j > hard_flat_i:
            k = max(i, hard_flat_i)
            return k, float(sess.c[k]), "hard_flat"
        if clock >= entry.exit_clock:
            return j, float(sess.c[j]), "time"

        high, low = float(sess.h[j]), float(sess.l[j])
        if entry.side == "long":
            if low <= stop:
                return j, float(stop), "stop"
            if entry.target_pts > 0 and high >= target:
                return j, float(target), "target"
            best = max(best, high)
            if entry.trail == "breakeven" and not be_armed and best >= sess.c[i] + entry.stop_pts:
                stop = max(stop, float(sess.c[i]))
                be_armed = True
            elif entry.trail == "atr":
                stop = max(stop, best - 1.0 * float(sess.atr[j]))
        else:
            if high >= stop:
                return j, float(stop), "stop"
            if entry.target_pts > 0 and low <= target:
                return j, float(target), "target"
            best = min(best, low)
            if entry.trail == "breakeven" and not be_armed and best <= sess.c[i] - entry.stop_pts:
                stop = min(stop, float(sess.c[i]))
                be_armed = True
            elif entry.trail == "atr":
                stop = min(stop, best + 1.0 * float(sess.atr[j]))

    last = len(sess.t) - 1
    return last, float(sess.c[last]), "session_end"


def _sell_trade(ctx: Context, sess: Session, entry: Entry
                ) -> Optional[Dict[str, Any]]:
    """Short premium: the exit is driven by the premium, not by an index stop."""
    expiry = _expiry_for(ctx, sess.day, True)
    if expiry is None:
        return None
    clock_in = sess.t[entry.i]
    spot_in = float(sess.c[entry.i])
    iv = opt.iv_for(ctx.iv_table, ctx.symbol, sess.day)
    strikes = _strikes(ctx, sess.day, expiry, clock_in, spot_in, iv, entry.legs)
    prem_in, _ = _leg_total(ctx, sess.day, expiry, clock_in, spot_in, iv,
                            strikes, entry.legs)
    if prem_in <= 0:
        return None
    limit = prem_in * (1.0 + entry.stop_frac)

    exit_i = len(sess.t) - 1
    prem_out = prem_in
    reason = "session_end"
    for j in range(entry.i + 1, len(sess.t)):
        clock = sess.t[j]
        # Worst of the bar's two extremes: a monotone move either way, not
        # both legs punished at once.
        up, _ = _leg_total(ctx, sess.day, expiry, clock, float(sess.h[j]), iv,
                           strikes, entry.legs)
        down, _ = _leg_total(ctx, sess.day, expiry, clock, float(sess.l[j]), iv,
                             strikes, entry.legs)
        adverse = max(up, down)
        if adverse >= limit:
            exit_i, reason = j, "premium_stop"
            prem_out = max(adverse, limit)
            break
        if clock > HARD_FLAT or clock >= entry.exit_clock:
            close_prem, _ = _leg_total(ctx, sess.day, expiry, clock,
                                       float(sess.c[j]), iv, strikes, entry.legs)
            exit_i, reason, prem_out = j, "time", close_prem
            break
    return _price_trade(ctx, sess, entry, exit_i, float(sess.c[exit_i]),
                        reason, prem_out_override=prem_out)


def backtest(symbol: str, sessions: Sequence[Session], template_name: str,
             params: Dict[str, Any], ctx: Context) -> List[Dict[str, Any]]:
    template = TEMPLATES[template_name]
    trades: List[Dict[str, Any]] = []
    for sess in sessions:
        if template_name == "expiry_strangle":
            expiry = _expiry_for(ctx, sess.day, True)
            sess.dte = None if expiry is None else (expiry - sess.day).days
        try:
            entries = template.plan(sess, params)
        except (KeyError, IndexError, ValueError, ZeroDivisionError):
            continue
        for entry in entries:
            if ctx.entry_delay:
                entry = Entry(i=entry.i + ctx.entry_delay, side=entry.side,
                              stop_pts=entry.stop_pts,
                              target_pts=entry.target_pts, trail=entry.trail,
                              premium=entry.premium, legs=entry.legs,
                              exit_clock=entry.exit_clock,
                              stop_frac=entry.stop_frac, note=entry.note)
            if entry.i >= len(sess.t) - 1:
                continue
            if entry.premium == "sell":
                row = _sell_trade(ctx, sess, entry)
            else:
                exit_i, exit_spot, reason = simulate_exit(sess, entry)
                row = _price_trade(ctx, sess, entry, exit_i, exit_spot, reason)
            if row:
                trades.append(row)
    return trades
