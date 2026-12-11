"""The strategy library the lab is allowed to test.

Hard rule: the language model never writes an execution loop.  It may choose a
template and tune the numbers in `params`, nothing else.  Every template below
is a normal Python function that the lab owner can read in a minute, and every
parameter is bounded by the values listed in `PARAMS`.

Adding a strategy means adding a function here and a test in
`tests/test_research_lab.py`.  That is deliberate friction: a new idea has to be
expressed as a rule, not as generated code.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple


@dataclass
class Leg:
    kind: str                 # "CE" or "PE"
    delta: float              # absolute delta at entry
    weight: float = 1.0       # 1.0 per leg; two legs => size each at 1.0


@dataclass
class Entry:
    i: int
    side: str                 # "long" or "short" on the index signal
    stop_pts: float           # index points from entry
    target_pts: float
    trail: str = "none"       # none | breakeven | atr
    premium: str = "buy"      # buy | sell
    legs: Tuple[Leg, ...] = ()
    exit_clock: str = "15:00"
    stop_frac: float = 0.25   # for sell-premium: loss as a fraction of credit
    note: str = ""


@dataclass
class Template:
    name: str
    family: str
    summary: str
    plan: Any
    params: Dict[str, Sequence[Any]]
    anchor: Dict[str, Any] = field(default_factory=dict)


# ------------------------------------------------------------------ helpers
def _first_at_or_after(times: Sequence[str], clock: str) -> Optional[int]:
    for i, t in enumerate(times):
        if t >= clock:
            return i
    return None


def _consecutive(closes: Sequence[float], i: int, level: float, above: bool) -> int:
    n = 0
    j = i
    while j >= 0 and ((closes[j] > level) if above else (closes[j] < level)):
        n += 1
        j -= 1
    return n


def _atr_at(sess, i: int) -> float:
    value = sess.atr[i] if i < len(sess.atr) else 0.0
    return value if value > 0 else 1.0


# --------------------------------------------------------------------- ORB
def plan_orb(sess, p: Dict[str, Any]) -> List[Entry]:
    """Classic opening-range breakout: N consecutive closes beyond the range,
    optional ATR buffer, stop on the range or on ATR, fixed R target."""
    mins = int(p["orb_minutes"])
    hi = sess.or_high.get(mins)
    lo = sess.or_low.get(mins)
    if hi is None or lo is None:
        return []
    width = max(hi - lo, 1e-9)
    confirm = int(p["confirm"])
    direction = p["direction"]
    start = _first_at_or_after(sess.t, p["entry_floor"])
    if start is None:
        return []
    cutoff = p["entry_cutoff"]
    out: List[Entry] = []
    used: List[Tuple[int, int]] = []

    for i in range(start, len(sess.t)):
        if sess.t[i] > cutoff:
            break
        if any(a <= i <= b for a, b in used):
            continue
        atr = _atr_at(sess, i)
        buf = float(p["buffer_atr"]) * atr
        close = sess.c[i]
        want_long = direction in ("both", "long")
        want_short = direction in ("both", "short")

        long_ok = (want_long
                   and close > hi + buf
                   and _consecutive(sess.c, i, hi + buf, True) >= confirm
                   and (not p["vwap_filter"] or close > sess.vwap[i]))
        short_ok = (want_short
                    and close < lo - buf
                    and _consecutive(sess.c, i, lo - buf, False) >= confirm
                    and (not p["vwap_filter"] or close < sess.vwap[i]))
        if not (long_ok or short_ok):
            continue
        side = "long" if long_ok else "short"
        if p["stop_mode"] == "range":
            stop = float(p["stop_mult"]) * width
        else:
            stop = float(p["stop_mult"]) * atr
        stop = max(stop, 0.15 * atr)
        entry = Entry(i=i, side=side, stop_pts=stop,
                      target_pts=float(p["rr"]) * stop,
                      trail=p["trail"], exit_clock=p["exit_clock"],
                      legs=(Leg("CE" if side == "long" else "PE", float(p["delta"])),),
                      note=f"orb{mins}/{confirm}")
        out.append(entry)
        used.append((i, len(sess.t)))
        if len(out) >= int(p["max_trades"]):
            break
    return out


# --------------------------------------------------------------- ORB retest
def plan_orb_retest(sess, p: Dict[str, Any]) -> List[Entry]:
    """Break out, then wait for a pullback that touches the level and resumes.
    Fewer trades, tighter stops, much lower whipsaw than raw ORB."""
    mins = int(p["orb_minutes"])
    hi = sess.or_high.get(mins)
    lo = sess.or_low.get(mins)
    if hi is None or lo is None:
        return []
    width = max(hi - lo, 1e-9)
    start = _first_at_or_after(sess.t, p["entry_floor"])
    if start is None:
        return []
    armed: Optional[Tuple[str, int]] = None
    out: List[Entry] = []
    max_wait = int(p["max_retest_bars"])

    for i in range(start, len(sess.t)):
        if sess.t[i] > p["entry_cutoff"]:
            break
        close = sess.c[i]
        atr = _atr_at(sess, i)
        if armed is None:
            if _consecutive(sess.c, i, hi, True) >= int(p["confirm"]):
                armed = ("long", i)
            elif _consecutive(sess.c, i, lo, False) >= int(p["confirm"]):
                armed = ("short", i)
            continue
        side, at = armed
        if i - at > max_wait:
            armed = None
            continue
        tol = float(p["tolerance_atr"]) * atr
        if side == "long":
            if close < lo:
                armed = None
                continue
            if sess.l[i] <= hi + tol and close > hi and close > sess.o[i]:
                out.append(Entry(i=i, side="long",
                                 stop_pts=float(p["stop_mult"]) * width,
                                 target_pts=float(p["rr"]) * float(p["stop_mult"]) * width,
                                 trail=p["trail"], exit_clock=p["exit_clock"],
                                 legs=(Leg("CE", float(p["delta"])),),
                                 note=f"retest{mins}"))
                break
        else:
            if close > hi:
                armed = None
                continue
            if sess.h[i] >= lo - tol and close < lo and close < sess.o[i]:
                out.append(Entry(i=i, side="short",
                                 stop_pts=float(p["stop_mult"]) * width,
                                 target_pts=float(p["rr"]) * float(p["stop_mult"]) * width,
                                 trail=p["trail"], exit_clock=p["exit_clock"],
                                 legs=(Leg("PE", float(p["delta"])),),
                                 note=f"retest{mins}"))
                break
    return out


# --------------------------------------------------------------- VWAP fade
def plan_vwap_fade(sess, p: Dict[str, Any]) -> List[Entry]:
    """Fade a stretch away from VWAP.  Works in chop, dies in a trend day, which
    is exactly why it belongs in a portfolio with a breakout sleeve."""
    start = _first_at_or_after(sess.t, p["entry_floor"])
    if start is None:
        return []
    out: List[Entry] = []
    for i in range(start, len(sess.t)):
        if sess.t[i] > p["entry_cutoff"]:
            break
        band = float(p["band_sigma"]) * sess.sigma[i] * (i ** 0.5)
        gap = sess.c[i] - sess.vwap[i]
        atr = _atr_at(sess, i)
        if gap > band and sess.c[i] < sess.o[i]:
            out.append(Entry(i=i, side="short",
                             stop_pts=float(p["stop_atr"]) * atr,
                             target_pts=abs(gap),
                             trail=p["trail"], exit_clock=p["exit_clock"],
                             legs=(Leg("PE", float(p["delta"])),), note="vwap"))
            return out
        if gap < -band and sess.c[i] > sess.o[i]:
            out.append(Entry(i=i, side="long",
                             stop_pts=float(p["stop_atr"]) * atr,
                             target_pts=abs(gap),
                             trail=p["trail"], exit_clock=p["exit_clock"],
                             legs=(Leg("CE", float(p["delta"])),), note="vwap"))
            return out
    return out


# ---------------------------------------------------------------- gap fade
def plan_gap_fade(sess, p: Dict[str, Any]) -> List[Entry]:
    """Fade an opening gap toward the previous close."""
    gap = sess.gap_pct
    if abs(gap) < float(p["min_gap_pct"]):
        return []
    start = _first_at_or_after(sess.t, p["entry_floor"])
    if start is None or start >= len(sess.t):
        return []
    side = "short" if gap > 0 else "long"
    atr = _atr_at(sess, start)
    target = abs(sess.c[start] - sess.prev_close)
    if target < 0.2 * atr:
        return []
    return [Entry(i=start, side=side,
                  stop_pts=float(p["stop_atr"]) * atr,
                  target_pts=target, trail=p["trail"],
                  exit_clock=p["exit_clock"],
                  legs=(Leg("CE" if side == "long" else "PE", float(p["delta"])),),
                  note=f"gap{gap:+.2f}%")]


# --------------------------------------------------------------- range fade
def plan_range_fade(sess, p: Dict[str, Any]) -> List[Entry]:
    """Fade the first hour's range edges after the breakout window has passed."""
    mins = int(p["orb_minutes"])
    hi = sess.or_high.get(mins)
    lo = sess.or_low.get(mins)
    if hi is None or lo is None:
        return []
    width = max(hi - lo, 1e-9)
    start = _first_at_or_after(sess.t, p["entry_floor"])
    if start is None:
        return []
    for i in range(start, len(sess.t)):
        if sess.t[i] > p["entry_cutoff"]:
            break
        atr = _atr_at(sess, i)
        if sess.h[i] >= hi + float(p["pierce_atr"]) * atr and sess.c[i] < hi:
            target = sess.c[i] - (sess.c[i] - lo) * float(p["target_frac"])
            return [Entry(i=i, side="short",
                          stop_pts=float(p["stop_atr"]) * atr + 0.25 * width,
                          target_pts=max(sess.c[i] - target, 0.3 * atr),
                          trail=p["trail"], exit_clock=p["exit_clock"],
                          legs=(Leg("PE", float(p["delta"])),), note="fade-high")]
        if sess.l[i] <= lo - float(p["pierce_atr"]) * atr and sess.c[i] > lo:
            target = sess.c[i] + (hi - sess.c[i]) * float(p["target_frac"])
            return [Entry(i=i, side="long",
                          stop_pts=float(p["stop_atr"]) * atr + 0.25 * width,
                          target_pts=max(target - sess.c[i], 0.3 * atr),
                          trail=p["trail"], exit_clock=p["exit_clock"],
                          legs=(Leg("CE", float(p["delta"])),), note="fade-low")]
    return []


# ------------------------------------------------------------ EMA pullback
def plan_ema_pullback(sess, p: Dict[str, Any]) -> List[Entry]:
    """Trade with a 9/21 EMA trend after a pullback to the fast EMA."""
    start = _first_at_or_after(sess.t, p["entry_floor"])
    if start is None:
        return []
    for i in range(max(start, 22), len(sess.t)):
        if sess.t[i] > p["entry_cutoff"]:
            break
        atr = _atr_at(sess, i)
        up = sess.ema9[i] > sess.ema21[i]
        down = sess.ema9[i] < sess.ema21[i]
        if up and sess.l[i] <= sess.ema9[i] + float(p["touch_atr"]) * atr and sess.c[i] > sess.ema9[i]:
            return [Entry(i=i, side="long",
                          stop_pts=float(p["stop_atr"]) * atr,
                          target_pts=float(p["rr"]) * float(p["stop_atr"]) * atr,
                          trail=p["trail"], exit_clock=p["exit_clock"],
                          legs=(Leg("CE", float(p["delta"])),), note="ema9/21")]
        if down and sess.h[i] >= sess.ema9[i] - float(p["touch_atr"]) * atr and sess.c[i] < sess.ema9[i]:
            return [Entry(i=i, side="short",
                          stop_pts=float(p["stop_atr"]) * atr,
                          target_pts=float(p["rr"]) * float(p["stop_atr"]) * atr,
                          trail=p["trail"], exit_clock=p["exit_clock"],
                          legs=(Leg("PE", float(p["delta"])),), note="ema9/21")]
    return []


# ---------------------------------------------------------------- Donchian
def plan_donchian(sess, p: Dict[str, Any]) -> List[Entry]:
    """N-bar intraday breakout with an ATR trail.  The closest thing to a pure
    trend-following sleeve and the natural hedge to the fade templates."""
    n = int(p["lookback"])
    start = max(_first_at_or_after(sess.t, p["entry_floor"]) or 0, n + 1)
    for i in range(start, len(sess.t)):
        if sess.t[i] > p["entry_cutoff"]:
            break
        atr = _atr_at(sess, i)
        hi = max(sess.h[i - n:i])
        lo = min(sess.l[i - n:i])
        if sess.c[i] > hi:
            return [Entry(i=i, side="long",
                          stop_pts=float(p["stop_atr"]) * atr,
                          target_pts=float(p["rr"]) * float(p["stop_atr"]) * atr,
                          trail="atr" if p["trail"] == "atr" else p["trail"],
                          exit_clock=p["exit_clock"],
                          legs=(Leg("CE", float(p["delta"])),), note=f"donchian{n}")]
        if sess.c[i] < lo:
            return [Entry(i=i, side="short",
                          stop_pts=float(p["stop_atr"]) * atr,
                          target_pts=float(p["rr"]) * float(p["stop_atr"]) * atr,
                          trail="atr" if p["trail"] == "atr" else p["trail"],
                          exit_clock=p["exit_clock"],
                          legs=(Leg("PE", float(p["delta"])),), note=f"donchian{n}")]
    return []


# ----------------------------------------------------------- sell premium
def plan_expiry_strangle(sess, p: Dict[str, Any]) -> List[Entry]:
    """Sell a delta-banded strangle on expiry day.  Defined risk by rule: the
    position is cut when the combined premium doubles (stop_frac), so it can
    never become a naked tail event in the backtest."""
    if sess.dte is None or sess.dte > int(p["max_dte"]):
        return []
    i = _first_at_or_after(sess.t, p["entry_floor"])
    if i is None:
        return []
    return [Entry(i=i, side="long", stop_pts=0.0, target_pts=0.0,
                  trail="none", premium="sell",
                  legs=(Leg("CE", float(p["short_delta"])),
                        Leg("PE", float(p["short_delta"]))),
                  exit_clock=p["exit_clock"],
                  stop_frac=float(p["stop_frac"]), note="strangle")]


TEMPLATES: Dict[str, Template] = {
    "orb": Template(
        "orb", "breakout",
        "opening range breakout, N close-confirmed bars beyond the range",
        plan_orb,
        {
            "orb_minutes": [15, 30, 45, 60],
            "confirm": [1, 2, 3],
            "buffer_atr": [0.0, 0.1, 0.25],
            "direction": ["both", "long", "short"],
            "vwap_filter": [False, True],
            "stop_mode": ["range", "atr"],
            "stop_mult": [0.4, 0.6, 1.0],
            "rr": [1.0, 1.5, 2.0, 3.0],
            "trail": ["none", "breakeven", "atr"],
            "entry_floor": ["09:45", "10:00", "10:30"],
            "entry_cutoff": ["11:30", "13:00", "14:30"],
            "exit_clock": ["15:00", "15:10"],
            "max_trades": [1, 2],
            "delta": [0.5, 0.35, 0.25],
        },
        anchor={"orb_minutes": 15, "confirm": 2, "buffer_atr": 0.0,
                "direction": "both", "vwap_filter": True, "stop_mode": "range",
                "stop_mult": 1.0, "rr": 2.0, "trail": "none",
                "entry_floor": "10:00", "entry_cutoff": "13:00",
                "exit_clock": "15:00", "max_trades": 1, "delta": 0.5},
    ),
    "orb_retest": Template(
        "orb_retest", "breakout",
        "wait for the breakout to be retested, then enter on the resumption",
        plan_orb_retest,
        {
            "orb_minutes": [15, 30, 45],
            "confirm": [1, 2],
            "tolerance_atr": [0.1, 0.25],
            "max_retest_bars": [3, 6, 12],
            "stop_mult": [0.5, 1.0, 1.5],
            "rr": [1.5, 2.0, 3.0],
            "trail": ["none", "breakeven"],
            "entry_floor": ["09:45", "10:00"],
            "entry_cutoff": ["11:30", "14:00"],
            "exit_clock": ["15:00"],
            "delta": [0.5, 0.35],
        },
        anchor={"orb_minutes": 15, "confirm": 1, "tolerance_atr": 0.1,
                "max_retest_bars": 6, "stop_mult": 1.0, "rr": 2.0,
                "trail": "none", "entry_floor": "09:45",
                "entry_cutoff": "14:00", "exit_clock": "15:00", "delta": 0.5},
    ),
    "vwap_fade": Template(
        "vwap_fade", "reversion",
        "fade an extended move away from VWAP with a rejection bar",
        plan_vwap_fade,
        {
            "band_sigma": [0.6, 1.0, 1.5],
            "stop_atr": [0.8, 1.2, 1.8],
            "trail": ["none", "breakeven"],
            "entry_floor": ["09:45", "10:30"],
            "entry_cutoff": ["13:00", "14:30"],
            "exit_clock": ["15:00", "15:10"],
            "delta": [0.5, 0.35, 0.25],
        },
        anchor={"band_sigma": 1.0, "stop_atr": 1.2, "trail": "none",
                "entry_floor": "09:45", "entry_cutoff": "14:30",
                "exit_clock": "15:00", "delta": 0.5},
    ),
    "gap_fade": Template(
        "gap_fade", "reversion",
        "fade an opening gap back toward the previous close",
        plan_gap_fade,
        {
            "min_gap_pct": [0.2, 0.4, 0.7],
            "stop_atr": [1.0, 1.5],
            "trail": ["none", "breakeven"],
            "entry_floor": ["09:20", "09:30"],
            "exit_clock": ["13:00", "15:00"],
            "delta": [0.5, 0.35],
        },
        anchor={"min_gap_pct": 0.3, "stop_atr": 1.2, "trail": "none",
                "entry_floor": "09:20", "exit_clock": "15:00", "delta": 0.5},
    ),
    "range_fade": Template(
        "range_fade", "reversion",
        "fade a failed pierce of the opening range after the breakout window",
        plan_range_fade,
        {
            "orb_minutes": [15, 30, 60],
            "pierce_atr": [0.1, 0.3],
            "stop_atr": [0.6, 1.0],
            "target_frac": [0.4, 0.7],
            "trail": ["none"],
            "entry_floor": ["10:30", "11:30"],
            "entry_cutoff": ["13:00", "14:30"],
            "exit_clock": ["15:00"],
            "delta": [0.5, 0.35],
        },
        anchor={"orb_minutes": 30, "pierce_atr": 0.1, "stop_atr": 0.8,
                "target_frac": 0.5, "trail": "none", "entry_floor": "10:30",
                "entry_cutoff": "14:30", "exit_clock": "15:00", "delta": 0.5},
    ),
    "ema_pullback": Template(
        "ema_pullback", "trend",
        "9/21 EMA trend with a pullback entry to the fast EMA",
        plan_ema_pullback,
        {
            "touch_atr": [0.0, 0.2, 0.4],
            "stop_atr": [0.8, 1.2, 1.8],
            "rr": [1.5, 2.0, 3.0],
            "trail": ["none", "breakeven", "atr"],
            "entry_floor": ["09:45", "10:30"],
            "entry_cutoff": ["13:00", "14:30"],
            "exit_clock": ["15:00"],
            "delta": [0.5, 0.35],
        },
        anchor={"touch_atr": 0.2, "stop_atr": 1.2, "rr": 2.0, "trail": "none",
                "entry_floor": "09:45", "entry_cutoff": "14:30",
                "exit_clock": "15:00", "delta": 0.5},
    ),
    "donchian": Template(
        "donchian", "trend",
        "N-bar high/low breakout with an ATR trail",
        plan_donchian,
        {
            "lookback": [9, 20, 40],
            "stop_atr": [1.0, 1.5],
            "rr": [2.0, 3.0, 5.0],
            "trail": ["none", "atr"],
            "entry_floor": ["10:00", "11:00"],
            "entry_cutoff": ["13:00", "14:30"],
            "exit_clock": ["15:00", "15:10"],
            "delta": [0.5, 0.35, 0.25],
        },
        anchor={"lookback": 20, "stop_atr": 1.2, "rr": 3.0, "trail": "atr",
                "entry_floor": "10:00", "entry_cutoff": "14:30",
                "exit_clock": "15:00", "delta": 0.5},
    ),
    "expiry_strangle": Template(
        "expiry_strangle", "premium",
        "sell a delta-banded strangle on expiry day with a hard loss cut",
        plan_expiry_strangle,
        {
            "max_dte": [0, 1],
            "short_delta": [0.15, 0.20, 0.30],
            "stop_frac": [0.5, 1.0, 2.0],
            "entry_floor": ["09:30", "10:00"],
            "exit_clock": ["13:00", "15:00"],
        },
        anchor={"max_dte": 1, "short_delta": 0.20, "stop_frac": 1.0,
                "entry_floor": "09:30", "exit_clock": "15:00"},
    ),
}

# Which templates are long premium (buy a CE/PE) and which sell premium.
SELL_PREMIUM = {"expiry_strangle"}
