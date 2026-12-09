"""TRIO - SMT trap + extreme order block (shadow-only candidate).

This is a faithful port of the rule that was measured in
``scripts/research_smc_rules.py``:

    FAMILIES["SMT trap + extreme OB"] = plan_smc(
        a, zone_kind="ob", require_two=True, min_rr=1.0)

so a live/shadow runtime can call it without importing the research harness.

The rule
--------
1. Confirmed fractal swings (``k=2``).  A pivot at bar ``j`` only becomes usable
   at bar ``j + 2``, so no bar can read the future.
2. Break of structure / change of character on a **close** through the last
   confirmed swing.  A break opposing the prior trend is a CHoCH.
3. Order blocks: at every BOS, the last opposite-close candle in the 10 bars
   before the break (a down candle for an up-BOS), recorded as a high/low zone.
4. SMT trap: at a CHoCH, count how many order blocks of the trade direction have
   been *swept* since they formed (price traded through the far side of the
   zone).  At least ``required_sweeps`` (2) must have been swept.
5. Entry at the **extreme** swept zone (deepest low for a long, highest high for
   a short) - the "extreme OB" of the reel.
6. Stop beyond that zone's far edge (0.10 x session ATR) and beyond the session
   wick (0.05 x session ATR).  Target at the nearest *pivot* within 40 bars,
   falling back to 2R.  Risk must be 2 points .. 6% of price and RR >= 1.
7. One signal per session, 12-bar (60 minute) maximum hold, stop checked before
   target, flat at 15:10.

Research parity details that matter
-----------------------------------
* **Session ATR scalar.**  The research engine stores one ATR value per session
  (``atr[min(10, n-1)]`` from a continuous Wilder series) and uses it for every
  stop in that session.  This class does the same when ``atr_ref`` is supplied;
  otherwise it derives the reference from a continuous Wilder ATR over the
  candle list it was given, at the session's 11th bar.
* **Scan start is bar 30, not 09:45.**  ``plan_smc`` iterated
  ``range(max(12, GATE_MIN), ...)`` where ``GATE_MIN = 30`` is a *minute-of-day*
  constant used as a *bar index*.  Bar 30 on a 5m NIFTY session is ~11:45, so the
  validated sample traded only the afternoon.  ``scan_start_bar`` therefore
  defaults to 30 for parity.  ``HONEST_SCAN_START_BAR = 6`` is the 09:45 gate;
  the shadow collector/report must label which one produced a signal.
* **Target uses the CHoCH close, not the entry.**  ``recent_target`` compares
  pivot highs/lows to ``close[i]`` and only the 2R fallback uses the fill price.
* **Risk/RR use the next bar's open** in research.  ``entry_mode="next_open"``
  reproduces that exactly and is what backfill/scoring uses.  ``"close"`` is the
  only honest live choice (the next bar has not printed); it is documented as a
  tick-level divergence.

Everything is stateless: each call replays the candle prefix it is given.

DISCLAIMER: educational purposes only, not financial advice.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, time as dtime, timedelta, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

IST = timezone(timedelta(hours=5, minutes=30))

SWING_K = 2
ATR_PERIOD = 14
OB_SEARCH_BARS = 10             # candles before a BOS that can hold the OB
SWEEP_LOOKBACK = 60             # zones older than this are ignored
STOP_ZONE_ATR = 0.10
STOP_WICK_ATR = 0.05
TARGET_LOOKBACK = 40
MIN_RISK_POINTS = 2.0
MAX_RISK_FRAC = 0.06
MIN_RR = 1.0
REQUIRED_SWEEPS = 2
MAX_HOLD_BARS = 12
MIN_SESSION_BARS = 60           # matches research_own_strategy.session_list
ENTRY_START = dtime(9, 45)
ENTRY_END = dtime(14, 25)       # next bar opens by 14:30, the research cutoff
FLAT_TIME = dtime(15, 10)
# Research parity: plan_smc() scanned from bar index 30 (~11:45).
RESEARCH_SCAN_START_BAR = 30
HONEST_SCAN_START_BAR = 6       # 09:45 on a session that opens at 09:15


# ---------------------------------------------------------------------------
# Data containers
# ---------------------------------------------------------------------------

@dataclass
class Zone:
    """An order block: the candle whose far side is the invalidation level."""

    index: int
    lo: float
    hi: float
    direction: int                  # +1 bullish OB, -1 bearish OB
    bos_index: int

    def as_dict(self) -> Dict[str, Any]:
        return {"index": self.index, "lo": round(self.lo, 2),
                "hi": round(self.hi, 2), "direction": self.direction,
                "bos_index": self.bos_index}


@dataclass
class SmtTrapSignal:
    """Signal shape compatible with ``candidate_pipeline`` (SMC-style)."""

    allowed: bool = False
    strategy: str = "smt_trap"
    variant: str = "bullish"            # "bullish" | "bearish"
    signal_type: str = "smt_trap_extreme_ob"
    entry_price: float = 0.0            # planned fill (close or next open)
    choch_close: float = 0.0            # close of the CHoCH bar
    trigger_price: float = 0.0          # extreme zone edge
    trigger_time: str = ""
    expiry: str = "weekly"
    option_type: str = "CE"
    target: float = 0.0
    stop_loss: float = 0.0
    reasoning: str = ""
    bar_index: int = -1
    underlying_symbol: str = "NIFTY"
    # SMT-specific diagnostics (logged by the shadow collector).
    sweep_count: int = 0
    swept_zones: List[Dict[str, Any]] = field(default_factory=list)
    extreme_zone: Optional[Dict[str, Any]] = None
    atr: float = 0.0
    risk_points: float = 0.0
    risk_reward: float = 0.0
    entry_rule: str = "close"
    max_hold_bars: int = MAX_HOLD_BARS
    choch_index: int = -1
    min_signal_bar: int = RESEARCH_SCAN_START_BAR


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _f(value: Any) -> Optional[float]:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _parse_ts(value: Any) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, datetime):
        ts = value
    else:
        try:
            ts = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
    return ts.replace(tzinfo=IST) if ts.tzinfo is None else ts.astimezone(IST)


def wilder_atr(highs: Sequence[float], lows: Sequence[float],
               closes: Sequence[float], period: int = ATR_PERIOD
               ) -> List[Optional[float]]:
    """Wilder ATR(14) exactly as ``research_own_strategy.indicators`` does."""
    n = len(closes)
    out: List[Optional[float]] = [None] * n
    if n == 0:
        return out
    trs = [highs[0] - lows[0]]
    for i in range(1, n):
        trs.append(max(highs[i] - lows[i],
                       abs(highs[i] - closes[i - 1]),
                       abs(lows[i] - closes[i - 1])))
    p = max(2, int(period))
    if n > p:
        out[p - 1] = sum(trs[:p]) / p
        for i in range(p, n):
            prev = out[i - 1]
            out[i] = ((float(prev) * (p - 1)) + trs[i]) / p
    return out


def fractal_pivots(highs: Sequence[float], lows: Sequence[float], k: int
                   ) -> Tuple[List[bool], List[bool]]:
    """Pivot flags with the research harness's strictness (``>`` left side)."""
    n = len(highs)
    ph = [False] * n
    pl = [False] * n
    for i in range(k, n - k):
        if highs[i] == max(highs[i - k:i + k + 1]) and highs[i] > highs[i - k]:
            ph[i] = True
        if lows[i] == min(lows[i - k:i + k + 1]) and lows[i] < lows[i - k]:
            pl[i] = True
    return ph, pl


def structure_series(highs: Sequence[float], lows: Sequence[float],
                     closes: Sequence[float], k: int
                     ) -> Tuple[List[bool], List[bool], List[str], List[int]]:
    """Confirmed swings, per-bar events, BOS indices and pivot flags."""
    n = len(closes)
    ph, pl = fractal_pivots(highs, lows, k)
    last_high = last_low = float("nan")
    lsh = [float("nan")] * n
    lsl = [float("nan")] * n
    for i in range(n):
        j = i - k
        if j >= 0:
            if ph[j]:
                last_high = float(highs[j])
            if pl[j]:
                last_low = float(lows[j])
        lsh[i], lsl[i] = last_high, last_low

    trend = 0
    event = [""] * n
    bos_idx: List[int] = []
    for i in range(1, n):
        if math.isfinite(lsh[i - 1]) and closes[i] > lsh[i - 1]:
            event[i] = "choch_up" if trend == -1 else "bos_up"
            trend = 1
            if event[i] == "bos_up":
                bos_idx.append(i)
        elif math.isfinite(lsl[i - 1]) and closes[i] < lsl[i - 1]:
            event[i] = "choch_dn" if trend == 1 else "bos_dn"
            trend = -1
            if event[i] == "bos_dn":
                bos_idx.append(i)
    return ph, pl, event, bos_idx


def order_blocks(opens: Sequence[float], highs: Sequence[float],
                 lows: Sequence[float], closes: Sequence[float],
                 event: Sequence[str], bos_idx: Sequence[int],
                 search_bars: int = OB_SEARCH_BARS) -> List[Zone]:
    """Last opposite-close candle before each BOS, exactly as researched."""
    zones: List[Zone] = []
    for b in bos_idx:
        start = max(0, b - search_bars)
        if event[b] == "bos_up":
            cand = [j for j in range(start, b) if closes[j] < opens[j]]
            if cand:
                j = cand[-1]
                zones.append(Zone(j, float(lows[j]), float(highs[j]), 1, b))
        else:
            cand = [j for j in range(start, b) if closes[j] > opens[j]]
            if cand:
                j = cand[-1]
                zones.append(Zone(j, float(lows[j]), float(highs[j]), -1, b))
    return zones


# ---------------------------------------------------------------------------
# Strategy
# ---------------------------------------------------------------------------

class SmtTrapStrategy:
    """SMT trap (>= 2 zones swept) + extreme OB entry.

    Parameters exist so the shadow collector can report both the research
    parity gate (bar 30) and the honest 09:45 gate.
    """

    strategy_name = "smt_trap"

    def __init__(
        self,
        *,
        swing_k: int = SWING_K,
        required_sweeps: int = REQUIRED_SWEEPS,
        min_rr: float = MIN_RR,
        min_risk_points: float = MIN_RISK_POINTS,
        max_risk_frac: float = MAX_RISK_FRAC,
        sweep_lookback: int = SWEEP_LOOKBACK,
        target_lookback: int = TARGET_LOOKBACK,
        stop_zone_atr: float = STOP_ZONE_ATR,
        stop_wick_atr: float = STOP_WICK_ATR,
        scan_start_bar: int = RESEARCH_SCAN_START_BAR,
        entry_start: dtime = ENTRY_START,
        entry_end: dtime = ENTRY_END,
        flat_time: dtime = FLAT_TIME,
        max_hold_bars: int = MAX_HOLD_BARS,
    ) -> None:
        self.swing_k = max(1, int(swing_k))
        self.required_sweeps = max(1, int(required_sweeps))
        self.min_rr = float(min_rr)
        self.min_risk_points = float(min_risk_points)
        self.max_risk_frac = float(max_risk_frac)
        self.sweep_lookback = max(2, int(sweep_lookback))
        self.target_lookback = max(2, int(target_lookback))
        self.stop_zone_atr = float(stop_zone_atr)
        self.stop_wick_atr = float(stop_wick_atr)
        self.scan_start_bar = max(0, int(scan_start_bar))
        self.entry_start = entry_start
        self.entry_end = entry_end
        self.flat_time = flat_time
        self.max_hold_bars = max(1, int(max_hold_bars))

    # -- runtime boundary ------------------------------------------------

    def evaluate_signal(
        self,
        candles: List[Dict[str, Any]],
        index: int,
        contract_specs: Optional[Dict[str, Any]] = None,
        underlying_symbol: str = "NIFTY",
    ) -> SmtTrapSignal:
        """Return a signal only on the bar that produces the session's plan."""
        result = SmtTrapSignal(underlying_symbol=underlying_symbol,
                               min_signal_bar=self.scan_start_bar)
        if not isinstance(candles, (list, tuple)) or index < 0 or index >= len(candles):
            return result
        cols = _columns(candles[:index + 1])
        if cols is None:
            return result
        stamps = cols["stamps"]
        current = stamps[index]
        if current is None:
            return result
        start = index
        day = current.date()
        while start > 0 and stamps[start - 1] is not None and stamps[start - 1].date() == day:
            start -= 1
        session = {key: values[start:index + 1] for key, values in cols.items()}
        atr_ref = self._atr_reference(cols, start, index)
        plan = self._plan_session(session, atr_ref, entry_mode="close",
                                  min_bars=0)
        if not plan or plan.get("blocked"):
            return result
        if plan["choch_index"] != len(session["close"]) - 1:
            return result
        result.allowed = True
        result.variant = plan["variant"]
        result.option_type = plan["option_type"]
        result.entry_price = plan["entry_price"]
        result.choch_close = plan["choch_close"]
        result.trigger_price = plan["trigger_price"]
        result.trigger_time = plan["trigger_time"]
        result.expiry = (contract_specs or {}).get("expiry_preference", "weekly")
        result.stop_loss = plan["stop_loss"]
        result.target = plan["target"]
        result.bar_index = index
        result.sweep_count = plan["sweep_count"]
        result.swept_zones = plan["swept_zones"]
        result.extreme_zone = plan["extreme_zone"]
        result.atr = plan["atr"]
        result.risk_points = plan["risk_points"]
        result.risk_reward = plan["risk_reward"]
        result.entry_rule = plan["entry_rule"]
        result.choch_index = plan["choch_index"]
        result.reasoning = plan["reasoning"]
        return result

    # -- backfill / parity ----------------------------------------------

    def scan_signals(self, candles: List[Dict[str, Any]],
                     underlying_symbol: str = "NIFTY",
                     *, entry_mode: str = "next_open"
                     ) -> Tuple[Dict[int, Dict[str, Any]], Dict[str, int]]:
        """Return one signal per session, keyed by its global CHoCH index.

        ``entry_mode="next_open"`` reproduces the research fill (and therefore
        its risk/RR/geometry filters).  ``"close"`` matches what a live scan can
        know when the CHoCH bar closes.
        """
        funnel = {"bars": 0, "sessions": 0, "sessions_with_plan": 0,
                  "no_trap": 0, "risk_blocked": 0, "rr_blocked": 0,
                  "outside_window": 0, "geometry_blocked": 0}
        signals: Dict[int, Dict[str, Any]] = {}
        if not candles:
            return signals, funnel
        cols = _columns(candles)
        if cols is None:
            return signals, funnel
        funnel["bars"] = len(candles)

        atr = wilder_atr(cols["high"], cols["low"], cols["close"], ATR_PERIOD)
        offsets = _session_offsets(cols["stamps"])
        for start, end in offsets:
            funnel["sessions"] += 1
            session = {key: values[start:end] for key, values in cols.items()}
            atr_ref = self._session_atr_ref(atr, start, end)
            plan = self._plan_session(session, atr_ref, entry_mode=entry_mode,
                                      funnel=funnel)
            if not plan:
                continue
            if plan.get("blocked"):
                funnel[plan["blocked"]] = funnel.get(plan["blocked"], 0) + 1
                signals[start + plan["choch_index"]] = plan
                continue
            funnel["sessions_with_plan"] += 1
            signals[start + plan["choch_index"]] = plan
        return signals, funnel

    # -- planning --------------------------------------------------------

    def _plan_session(self, session: Dict[str, List[float]],
                      atr_ref: Optional[float], *, entry_mode: str,
                      funnel: Optional[Dict[str, int]] = None,
                      min_bars: int = MIN_SESSION_BARS
                      ) -> Optional[Dict[str, Any]]:
        """First valid plan in one session, or a ``blocked`` marker.

        ``min_bars`` is a *data-quality* floor for backfill (the research
        session filter).  A live scan passes ``0``: at 11:45 the session has
        only ~31 bars, and a 60-bar floor would suppress every signal until
        the afternoon.
        """
        opens = session["open"]
        highs = session["high"]
        lows = session["low"]
        closes = session["close"]
        stamps = session["stamps"]
        n = len(closes)
        if n < max(2, int(min_bars)):
            return None
        if atr_ref is None or not math.isfinite(float(atr_ref)):
            sample = [abs(highs[j] - lows[j]) for j in range(min(20, n))]
            atr_ref = (sum(sample) / len(sample)) if sample else 0.0
            atr_ref = float(atr_ref) or 10.0

        ph, pl, event, bos_idx = structure_series(
            highs, lows, closes, self.swing_k)
        zones = order_blocks(opens, highs, lows, closes, event, bos_idx)
        # ``next_open`` needs i+1, so it stops at n-2 exactly as research did.
        # Live close-mode may plan on the current completed bar (i = n-1).
        cutoff = min(n - 2, 315) if entry_mode == "next_open" else min(n, 316)
        for i in range(max(2, self.scan_start_bar), max(0, cutoff)):
            ev = event[i]
            if ev not in {"choch_up", "choch_dn"}:
                continue
            long_ = ev == "choch_up"
            if entry_mode == "next_open":
                entry = float(opens[i + 1])
            else:
                entry = float(closes[i])
                if not self._entry_window(stamps[i], i, strict=False):
                    continue
            plan, reason = self._plan(
                i, long_, zones, highs, lows, closes, ph, pl,
                float(atr_ref), stamps, entry, entry_mode)
            if plan is None:
                if funnel is not None and reason:
                    funnel[reason] = funnel.get(reason, 0) + 1
                continue
            if entry_mode == "next_open" and not self._entry_window(
                    stamps[i + 1], i + 1, strict=True):
                plan["blocked"] = "outside_window"
                return plan
            # Research stops at the first generated plan even if the fill
            # geometry then rejects it; it never retries a later CHoCH.
            if not self._geometry_ok(plan, entry, closes[i]):
                plan["blocked"] = "geometry_blocked"
            return plan
        return None

    def _plan(self, i: int, long_: bool, zones: Sequence[Zone],
              highs: Sequence[float], lows: Sequence[float],
              closes: Sequence[float], ph: Sequence[bool],
              pl: Sequence[bool], atr_ref: float,
              stamps: Sequence[Optional[datetime]], entry: float,
              entry_mode: str) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        if not math.isfinite(atr_ref) or atr_ref <= 0:
            return None, None
        start = max(8, i - self.sweep_lookback)
        desired = 1 if long_ else -1
        swept: List[Zone] = []
        for z in zones:
            if z.direction != desired or not (start <= z.index < i):
                continue
            window_low = min(lows[z.index + 1:i + 1])
            window_high = max(highs[z.index + 1:i + 1])
            if long_ and window_low <= z.lo:
                swept.append(z)
            elif not long_ and window_high >= z.hi:
                swept.append(z)
        if len(swept) < self.required_sweeps:
            return None, "no_trap"

        extreme = (min(swept, key=lambda z: z.lo) if long_
                   else max(swept, key=lambda z: z.hi))
        wick = (min(lows[start:i + 1]) if long_
                else max(highs[start:i + 1]))
        if long_:
            stop = extreme.lo - self.stop_zone_atr * atr_ref
            stop = min(stop, wick - self.stop_wick_atr * atr_ref)
        else:
            stop = extreme.hi + self.stop_zone_atr * atr_ref
            stop = max(stop, wick + self.stop_wick_atr * atr_ref)

        risk = (entry - stop) if long_ else (stop - entry)
        if risk < self.min_risk_points or risk > self.max_risk_frac * entry:
            return None, "risk_blocked"

        target = self._target(i, long_, float(closes[i]), entry, risk,
                              highs, lows, ph=ph, pl=pl)
        if target is None:
            return None, "rr_blocked"
        rr = abs(target - entry) / risk
        if rr < self.min_rr:
            return None, "rr_blocked"

        ts = stamps[i]
        return {
            "variant": "bullish" if long_ else "bearish",
            "option_type": "CE" if long_ else "PE",
            "entry_price": float(entry),
            "choch_close": float(closes[i]),
            "trigger_price": extreme.lo if long_ else extreme.hi,
            "trigger_time": ts.isoformat() if ts else "",
            "stop_loss": float(stop),
            "target": float(target),
            "sweep_count": len(swept),
            "swept_zones": [z.as_dict() for z in swept],
            "extreme_zone": extreme.as_dict(),
            "atr": round(float(atr_ref), 2),
            "risk_points": round(risk, 2),
            "risk_reward": round(rr, 2),
            "entry_rule": entry_mode,
            "choch_index": i,
            "reasoning": (
                f"SMT trap {('bullish' if long_ else 'bearish')}: "
                f"{len(swept)} zones swept, extreme OB "
                f"{extreme.lo:.2f}-{extreme.hi:.2f}, CHoCH close {closes[i]:.2f}, "
                f"stop {stop:.2f}, target {target:.2f}, RR {rr:.2f}"
            ),
        }, None

    def _target(self, i: int, long_: bool, choch_close: float, entry: float,
                risk: float, highs: Sequence[float], lows: Sequence[float],
                ph: Optional[Sequence[bool]] = None,
                pl: Optional[Sequence[bool]] = None) -> Optional[float]:
        """Nearest unbroken pivot beyond the CHoCH close, else 2R from entry."""
        fallback = entry + 2.0 * risk if long_ else entry - 2.0 * risk
        if ph is None or pl is None:
            return fallback
        lo = max(0, i - self.target_lookback)
        cands: List[float] = []
        for j in range(lo, i):
            if long_ and ph[j] and highs[j] > choch_close:
                cands.append(highs[j])
            elif not long_ and pl[j] and lows[j] < choch_close:
                cands.append(lows[j])
        if not cands:
            return fallback
        target = max(cands) if long_ else min(cands)
        if (long_ and target <= entry) or (not long_ and target >= entry):
            return None
        return float(target)

    # -- helpers ---------------------------------------------------------

    def _session_atr_ref(self, atr: Sequence[Optional[float]],
                         start: int, end: int) -> Optional[float]:
        idx = start + min(10, max(0, end - start - 1))
        value = atr[idx] if 0 <= idx < len(atr) else None
        return float(value) if value is not None and math.isfinite(value) else None

    def _atr_reference(self, cols: Dict[str, List[Any]], start: int,
                       index: int) -> Optional[float]:
        # Continuous Wilder ATR over the prefix the runtime supplied, as the
        # research engine did over its full frame.
        atr = wilder_atr(cols["high"][:index + 1], cols["low"][:index + 1],
                         cols["close"][:index + 1], ATR_PERIOD)
        return self._session_atr_ref(atr, start, index + 1)

    def _entry_window(self, ts: Optional[datetime], index: int,
                      *, strict: bool) -> bool:
        if ts is not None:
            end = self.entry_end if not strict else dtime(14, 30)
            start = self.entry_start if not strict else dtime(11, 45)
            return start <= ts.time() <= end
        minutes = 9 * 60 + 15 + index * 5
        now = dtime((minutes // 60) % 24, minutes % 60)
        end = self.entry_end if not strict else dtime(14, 30)
        start = self.entry_start if not strict else dtime(11, 45)
        return start <= now <= end

    @staticmethod
    def _geometry_ok(plan: Dict[str, Any], entry: float,
                     close: float) -> bool:
        if plan.get("blocked"):
            return False
        long_ = plan["variant"] == "bullish"
        stop, target = plan["stop_loss"], plan["target"]
        price = entry if plan.get("entry_rule") == "next_open" else close
        if long_:
            return stop < price < target
        return target < price < stop


# ---------------------------------------------------------------------------
# Column extraction
# ---------------------------------------------------------------------------

def _columns(candles: Sequence[Any]) -> Optional[Dict[str, List[Any]]]:
    cols: Dict[str, List[Any]] = {"open": [], "high": [], "low": [],
                                  "close": [], "stamps": []}
    for candle in candles:
        if isinstance(candle, dict):
            o, h = _f(candle.get("open")), _f(candle.get("high"))
            l, c = _f(candle.get("low")), _f(candle.get("close"))
            stamp = candle.get("timestamp")
        else:
            o = h = l = c = None
            stamp = None
        if None in (o, h, l, c):
            return None
        cols["open"].append(o)
        cols["high"].append(h)
        cols["low"].append(l)
        cols["close"].append(c)
        cols["stamps"].append(_parse_ts(stamp))
    return cols


def _session_offsets(stamps: Sequence[Optional[datetime]]
                     ) -> List[Tuple[int, int]]:
    offsets: List[Tuple[int, int]] = []
    start = 0
    for i in range(1, len(stamps) + 1):
        if i == len(stamps) or (
                stamps[i] is not None and stamps[start] is not None
                and stamps[i].date() != stamps[start].date()):
            if i - start >= MIN_SESSION_BARS:
                offsets.append((start, i))
            start = i
    return offsets


__all__ = [
    "SmtTrapStrategy",
    "SmtTrapSignal",
    "Zone",
    "fractal_pivots",
    "order_blocks",
    "structure_series",
    "wilder_atr",
    "RESEARCH_SCAN_START_BAR",
    "HONEST_SCAN_START_BAR",
]
