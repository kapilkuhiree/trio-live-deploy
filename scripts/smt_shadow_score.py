"""Grade ``smt_trap`` shadow signals on real archived option quotes.

The SMT-trap sleeve is log-only: the live scanner writes a ``shadow_signal``
row, never an order.  This tool turns those rows into an honest P&L report
*before* anyone is tempted to promote the sleeve.

What it does, per distinct signal
---------------------------------
1. Rebuilds the session from archived 5-minute underlying bars (analytics
   ``spot_bars``; falls back to the cached NIFTY frame for days the sidecar
   does not cover).
2. Re-applies the researched exit on the **underlying**: enter at the open of
   the bar after the CHoCH, stop before target, 12-bar cap, flat at 15:10.
3. Prices the option three ways:

   * ``real``   - entry at the archived executable **ask**, exit at the
                  executable **bid** (bounded carry-forward, flagged);
   * ``candle`` - entry at the entry 5-minute option candle's **high** and exit
                  at the exit candle's **low** (a conservative proxy; it is
                  *not* an executable quote and is reported separately);
   * ``bs14``   - the research model: Black-Scholes at 14% IV with intraday
                  theta, same strike/expiry/underlying entry and exit.

4. Charges the repo's own cost model (``research_own_strategy.costs``) and
   reports net, PF, max drawdown, t-stat, monthly and DTE/IV stability.

Every miss is reported with a reason.  The option archive is thin, so coverage
matters more than the headline number: a strategy that cannot be priced is not
validated, it is unmeasured.

    python scripts/smt_shadow_score.py
    python scripts/smt_shadow_score.py --strategies smt_trap --json output/smt_shadow_score.json
    python scripts/smt_shadow_score.py --backfill 60 --verbose

``--backfill`` synthesises signals from the cached 5m history using the
parity-verified strategy module.  It exists to smoke-test the scorer and to
show what the sleeve *would* have logged; it is labelled ``backfill`` and is not
the live ledger.

Nothing here writes to the ledger, the archive, or any runtime state.
"""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import research_own_strategy as rs  # noqa: E402
import research_nifty_opt_vs_fut as of  # noqa: E402

from src.options_archive_analytics import (  # noqa: E402
    day_bounds_ms,
    default_analytics_path,
    select_contract,
)
from src.zerodha_option_archive import default_archive_path  # noqa: E402
from strategies.smt_trap_strategy import (  # noqa: E402
    HONEST_SCAN_START_BAR,
    RESEARCH_SCAN_START_BAR,
    SmtTrapStrategy,
)

IST = timezone(timedelta(hours=5, minutes=30))
DEFAULT_LOG = ROOT / "output" / "trade_log.jsonl"
SLOT_SECONDS = 300
SESSION_START_MIN = 9 * 60 + 15          # 09:15 IST
GATE_MIN = rs.GATE_MIN                   # 30  = 09:45, minutes after session open
CUTOFF_MIN = rs.CUTOFF_MIN               # 315 = 14:30
FLAT_MIN = rs.FLAT_MIN                   # 355 = 15:10
MAX_HOLD = 12
STEP = 50
IV_BUCKETS = ((0.0, 18.0), (18.0, 22.0), (22.0, 28.0), (28.0, float("inf")))
DTE_BUCKETS = ((0.0, 1.0), (1.0, 2.0), (2.0, 3.0), (3.0, float("inf")))
STRUCTURE_REASONS = {
    "no_underlying_bars",
    "missing_structure_levels",
    "choch_bar_missing",
    "no_entry_bar",
    "entry_outside_window",
    "geometry_rejected",
}


# ---------------------------------------------------------------------------
# Ledger loading (kept local so the scorer does not import the paper engine)
# ---------------------------------------------------------------------------

def parse_ts(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        stamp = value
    elif value in (None, ""):
        return None
    else:
        try:
            stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=IST)
    return stamp.astimezone(IST)


def _finite(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def load_records(path: Path, include_test: bool = False) -> List[Dict[str, Any]]:
    if not path.exists():
        return []
    records: List[Dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(record, dict):
            continue
        if not include_test and str(record.get("mode") or "") == "test":
            continue
        records.append(record)
    return records


def _sleeve(value: Any) -> str:
    return "".join(ch for ch in str(value or "").lower() if ch.isalnum())


def build_shadow_signals(
    records: Iterable[Dict[str, Any]],
    *,
    strategies: Sequence[str],
    start: Optional[str] = None,
    end: Optional[str] = None,
) -> Tuple[List[Dict[str, Any]], int, Dict[str, int]]:
    """One normalised signal per distinct (day, slot, contract)."""
    wanted = {_sleeve(item) for item in strategies if str(item).strip()}
    seen: set[tuple] = set()
    signals: List[Dict[str, Any]] = []
    raw = 0
    skipped: Counter[str] = Counter()
    for record in records:
        if str(record.get("event") or "") != "shadow_signal":
            continue
        strategy = str(record.get("strategy") or "").strip().lower()
        if wanted and _sleeve(strategy) not in wanted:
            skipped["other_sleeve"] += 1
            continue
        raw += 1
        when = parse_ts(record.get("observed_at")) or parse_ts(record.get("ts"))
        if when is None:
            skipped["no_timestamp"] += 1
            continue
        day = when.date().isoformat()
        if start and day < start:
            continue
        if end and day > end:
            continue
        underlying = str(record.get("underlying") or "").strip().upper()
        kind = str(record.get("kind") or record.get("option_type") or "").strip().upper()
        strike = _finite(record.get("strike"))
        expiry = str(record.get("expiry") or "").strip().upper() or None
        signal_ts = parse_ts(record.get("signal_timestamp")) or when
        slot = (when.hour * 3600 + when.minute * 60 + when.second) // SLOT_SECONDS
        key = (day, slot, underlying, expiry, strike, kind)
        if key in seen:
            continue
        seen.add(key)
        direction = str(record.get("direction") or "").strip().lower()
        if direction not in {"bullish", "bearish"}:
            direction = "bearish" if kind == "PE" else "bullish"
        stop = _finite(record.get("underlying_stop_loss") or record.get("stop_loss"))
        target = _finite(record.get("underlying_target") or record.get("target"))
        signals.append({
            "strategy": strategy or "smt_trap",
            "source": "ledger",
            "day": day,
            "slot": slot,
            "underlying": underlying or "NIFTY",
            "kind": kind,
            "strike": strike,
            "expiry": expiry,
            "direction": direction,
            "signal_ts": signal_ts.isoformat(),
            "signal_ts_ms": int(round(signal_ts.timestamp() * 1000)),
            "observed_ts": when.isoformat(),
            "stop": stop,
            "target": target,
            "strike_drift_hint": _finite(record.get("strike_drift_pct")),
            "chain_source": record.get("chain_source") or "live",
            "vwap_would_block": bool(record.get("vwap_would_block")),
            "collides_with_tradable": bool(record.get("collides_with_tradable")),
        })
    signals.sort(key=lambda item: (item["signal_ts"], item["underlying"]))
    return signals, raw, dict(skipped)


def backfill_signals(
    *,
    days: int = 60,
    scan_start: int = RESEARCH_SCAN_START_BAR,
    underlying: str = "NIFTY",
) -> List[Dict[str, Any]]:
    """Signals the parity-verified sleeve would have logged on cached history."""
    frame = rs.load_frame()
    candles: List[Dict[str, Any]] = []
    for stamp, row in frame.iterrows():
        candles.append({
            "timestamp": stamp.isoformat(),
            "open": float(row["Open"]),
            "high": float(row["High"]),
            "low": float(row["Low"]),
            "close": float(row["Close"]),
        })
    last_days = sorted({candle["timestamp"][:10] for candle in candles})[-max(1, days):]
    signals, _funnel = SmtTrapStrategy(scan_start_bar=scan_start).scan_signals(
        candles, underlying_symbol=underlying, entry_mode="next_open")
    keep = set(last_days)
    out: List[Dict[str, Any]] = []
    for index, plan in sorted(signals.items()):
        if plan.get("blocked"):
            continue
        candle = candles[index]
        day = candle["timestamp"][:10]
        if day not in keep:
            continue
        bullish = plan["variant"] == "bullish"
        entry = float(plan["entry_price"])
        signal_ts = plan["trigger_time"] or candle["timestamp"]
        when = parse_ts(signal_ts) or parse_ts(candle["timestamp"])
        if when is None:
            continue
        out.append({
            "strategy": "smt_trap",
            "source": "backfill",
            "day": day,
            "slot": (when.hour * 3600 + when.minute * 60 + when.second) // SLOT_SECONDS,
            "underlying": underlying,
            "kind": "CE" if bullish else "PE",
            "strike": round(entry / STEP) * STEP,
            "expiry": None,
            "direction": "bullish" if bullish else "bearish",
            "signal_ts": when.isoformat(),
            "signal_ts_ms": int(round(when.timestamp() * 1000)),
            "observed_ts": when.isoformat(),
            "stop": float(plan["stop_loss"]),
            "target": float(plan["target"]),
            "strike_drift_hint": None,
            "chain_source": "backfill",
            "vwap_would_block": False,
            "collides_with_tradable": False,
        })
    return out


# ---------------------------------------------------------------------------
# Underlying bars and structural exit
# ---------------------------------------------------------------------------

def _session_minutes(ts_ms: int) -> int:
    stamp = datetime.fromtimestamp(ts_ms / 1000.0, IST)
    return (stamp.hour * 60 + stamp.minute) - SESSION_START_MIN


class SpotBook:
    """5-minute underlying bars, analytics sidecar first, pickle fallback."""

    def __init__(self, analytics_path: Path) -> None:
        self.analytics_path = Path(analytics_path)
        self._connection: Optional[sqlite3.Connection] = None
        self._cache: Dict[Tuple[str, str], List[Dict[str, float]]] = {}
        self._frame = None

    def _connect(self) -> Optional[sqlite3.Connection]:
        if self._connection is None and self.analytics_path.exists():
            self._connection = sqlite3.connect(str(self.analytics_path))
            self._connection.row_factory = sqlite3.Row
        return self._connection

    def bars(self, underlying: str, day: str) -> List[Dict[str, float]]:
        key = (underlying.upper(), day)
        if key in self._cache:
            return self._cache[key]
        bars: List[Dict[str, float]] = []
        connection = self._connect()
        if connection is not None:
            start_ms, end_ms = day_bounds_ms(day)
            rows = connection.execute(
                """SELECT timestamp_ms, open, high, low, close
                     FROM spot_bars
                    WHERE UPPER(underlying)=?
                      AND timestamp_ms>=? AND timestamp_ms<=?
                    ORDER BY timestamp_ms""",
                (underlying.upper(), start_ms, end_ms),
            ).fetchall()
            bars = [{
                "ts_ms": int(row["timestamp_ms"]),
                "open": float(row["open"]),
                "high": float(row["high"]),
                "low": float(row["low"]),
                "close": float(row["close"]),
                "source": "analytics",
            } for row in rows]
        if not bars:
            bars = self._from_pickle(underlying.upper(), day)
        self._cache[key] = bars
        return bars

    def _from_pickle(self, underlying: str, day: str) -> List[Dict[str, float]]:
        if underlying != "NIFTY":
            return []
        if self._frame is None:
            try:
                self._frame = rs.load_frame()
            except (FileNotFoundError, OSError):
                self._frame = False
        if self._frame is False:
            return []
        frame = self._frame
        mask = frame.index.date.astype(str) == day
        if not bool(mask.any()):
            return []
        out: List[Dict[str, float]] = []
        for stamp, row in frame[mask].iterrows():
            out.append({
                "ts_ms": int(round(stamp.timestamp() * 1000)),
                "open": float(row["Open"]),
                "high": float(row["High"]),
                "low": float(row["Low"]),
                "close": float(row["Close"]),
                "source": "pickle",
            })
        return out


def find_bar(bars: Sequence[Dict[str, float]], ts_ms: int) -> Optional[int]:
    """Index of the 5-minute bar containing ``ts_ms`` (nearest, <= 2.5 min)."""
    best = None
    best_gap = 150_000
    for index, bar in enumerate(bars):
        gap = abs(int(bar["ts_ms"]) - int(ts_ms))
        if gap < best_gap:
            best, best_gap = index, gap
    return best


def resolve_structure(signal: Dict[str, Any],
                      bars: Sequence[Dict[str, float]]
                      ) -> Dict[str, Any]:
    """Apply the researched underlying exit exactly (stop -> target -> flat)."""
    if not bars:
        return {"status": "miss", "reason": "no_underlying_bars"}
    if signal.get("stop") is None or signal.get("target") is None:
        return {"status": "miss", "reason": "missing_structure_levels"}
    choch = find_bar(bars, int(signal["signal_ts_ms"]))
    if choch is None:
        return {"status": "miss", "reason": "choch_bar_missing"}
    entry_idx = choch + 1
    if entry_idx >= len(bars):
        return {"status": "miss", "reason": "no_entry_bar"}
    entry_minutes = _session_minutes(int(bars[entry_idx]["ts_ms"]))
    if entry_minutes < GATE_MIN or entry_minutes > CUTOFF_MIN:
        return {"status": "miss", "reason": "entry_outside_window",
                "entry_minutes": entry_minutes}
    entry = float(bars[entry_idx]["open"])
    stop = float(signal["stop"])
    target = float(signal["target"])
    long_ = signal["direction"] == "bullish"
    if long_ and not (stop < entry < target):
        return {"status": "miss", "reason": "geometry_rejected",
                "entry": entry, "stop": stop, "target": target}
    if not long_ and not (target < entry < stop):
        return {"status": "miss", "reason": "geometry_rejected",
                "entry": entry, "stop": stop, "target": target}

    last = len(bars) - 1
    exit_idx = min(last, entry_idx + MAX_HOLD)
    reason = "time"
    for j in range(entry_idx, min(len(bars), entry_idx + MAX_HOLD + 1)):
        bar = bars[j]
        if (long_ and float(bar["low"]) <= stop) or (
                not long_ and float(bar["high"]) >= stop):
            exit_idx, reason = j, "stop"
            break
        if (long_ and float(bar["high"]) >= target) or (
                not long_ and float(bar["low"]) <= target):
            exit_idx, reason = j, "target"
            break
        if _session_minutes(int(bar["ts_ms"])) >= FLAT_MIN:
            exit_idx, reason = j, "flat"
            break
    level = (stop if reason == "stop"
             else target if reason == "target"
             else float(bars[exit_idx]["close"]))
    points = (level - entry) if long_ else (entry - level)
    return {
        "status": "matched",
        "long": long_,
        "entry_idx": entry_idx,
        "exit_idx": exit_idx,
        "entry_ts_ms": int(bars[entry_idx]["ts_ms"]),
        "exit_ts_ms": int(bars[exit_idx]["ts_ms"]),
        "entry_minutes": entry_minutes,
        "exit_minutes": _session_minutes(int(bars[exit_idx]["ts_ms"])),
        "entry_spot": entry,
        "exit_spot": float(level),
        "exit_reason": reason,
        "underlying_points": points,
        "underlying_source": bars[entry_idx].get("source"),
    }


# ---------------------------------------------------------------------------
# Option pricing
# ---------------------------------------------------------------------------

def _valid_quote(row: sqlite3.Row) -> Optional[Dict[str, Any]]:
    bid = _finite(row["bid"])
    ask = _finite(row["ask"])
    if bid is None or ask is None or bid <= 0 or ask <= 0 or bid >= ask:
        return None
    if row["executable"] is not None and int(row["executable"]) != 1:
        return None
    return {
        "ts_ms": int(row["observed_at_ms"]),
        "source_ts_ms": int(row["source_timestamp_ms"] or 0),
        "bid": bid,
        "ask": ask,
    }


def load_quotes(connection: sqlite3.Connection, contract_id: int,
                day: str) -> List[Dict[str, Any]]:
    start_ms, end_ms = day_bounds_ms(day)
    rows = connection.execute(
        """SELECT observed_at_ms, source_timestamp_ms, bid, ask, executable
             FROM quotes
            WHERE contract_id=? AND observed_at_ms>=? AND observed_at_ms<=?
            ORDER BY observed_at_ms""",
        (int(contract_id), start_ms, end_ms),
    ).fetchall()
    return [quote for quote in (_valid_quote(row) for row in rows) if quote]


def pick_quote(quotes: Sequence[Dict[str, Any]], bar_ts_ms: int,
               *, carry_ms: int, skew_ms: int) -> Optional[Dict[str, Any]]:
    """Nearest executable quote inside the bounded window around ``bar_ts_ms``."""
    lo, hi = bar_ts_ms - skew_ms, bar_ts_ms + carry_ms
    candidates = [quote for quote in quotes if lo <= quote["ts_ms"] <= hi]
    if not candidates:
        return None
    quote = min(candidates, key=lambda item: abs(item["ts_ms"] - bar_ts_ms))
    out = dict(quote)
    out["carried"] = abs(quote["ts_ms"] - bar_ts_ms) > 60_000
    return out


def load_option_candles(connection: sqlite3.Connection, contract_id: int,
                        day: str) -> Dict[int, Dict[str, float]]:
    start_ms, end_ms = day_bounds_ms(day)
    rows = connection.execute(
        """SELECT timestamp_ms, open, high, low, close
             FROM candles
            WHERE contract_id=? AND interval='5minute'
              AND timestamp_ms>=? AND timestamp_ms<=?
            ORDER BY timestamp_ms""",
        (int(contract_id), start_ms, end_ms),
    ).fetchall()
    return {
        int(row["timestamp_ms"]): {
            "open": float(row["open"]),
            "high": float(row["high"]),
            "low": float(row["low"]),
            "close": float(row["close"]),
        }
        for row in rows
    }


def quote_iv(analytics_path: Path,
             contract: Dict[str, Any], ts_ms: int,
             *, skew_ms: int = 360_000) -> Dict[str, Any]:
    """Nearest archived implied-vol / DTE observation, if any."""
    if not Path(analytics_path).exists():
        return {}
    connection = sqlite3.connect(str(analytics_path))
    connection.row_factory = sqlite3.Row
    try:
        row = connection.execute(
            """SELECT implied_vol, dte_days, dte_years, spot, moneyness
                 FROM quote_analytics
                WHERE contract_id=? AND observed_at_ms>=? AND observed_at_ms<=?
                  AND implied_vol IS NOT NULL
                ORDER BY ABS(observed_at_ms-?) LIMIT 1""",
            (int(contract["contract_id"]), ts_ms - skew_ms, ts_ms + skew_ms, ts_ms),
        ).fetchone()
    finally:
        connection.close()
    if row is None:
        return {}
    iv = _finite(row["implied_vol"])
    if iv is not None and iv <= 1.5:
        iv *= 100.0
    return {
        "iv": iv,
        "dte": _finite(row["dte_days"]),
        "spot": _finite(row["spot"]),
        "moneyness": _finite(row["moneyness"]),
    }


def _bs_premium(spot: float, strike: float, dte_days: float,
                minutes: int, kind: str) -> float:
    years = of.years_left(max(dte_days, 0.0), float(minutes))
    return float(of.bs(spot, strike, years, kind))


def _costs(entry: float, exit_: float, lots: int = 1) -> float:
    return float(rs.costs(entry, exit_, max(1, int(lots))))


def _pnl(entry: float, exit_: float, lots: int = 1) -> Tuple[float, float, float]:
    qty = rs.LOT * max(1, int(lots))
    gross = (exit_ - entry) * qty
    cost = _costs(entry, exit_, lots)
    return gross, cost, gross - cost


def grade_signal(
    signal: Dict[str, Any],
    spot_book: SpotBook,
    connection: sqlite3.Connection,
    analytics_path: Path,
    *,
    max_strike_drift: float = 0.02,
    carry_ms: int = 360_000,
    skew_ms: int = 5_000,
    lots: int = 1,
) -> Dict[str, Any]:
    """Resolve one signal on underlying bars, then price it three ways."""
    base = {
        "signal": signal,
        "status": "miss",
        "reason": "",
        "pricing": {},
    }
    bars = spot_book.bars(signal["underlying"], signal["day"])
    structure = resolve_structure(signal, bars)
    base["structure"] = structure
    if structure["status"] != "matched":
        base["reason"] = structure["reason"]
        return base

    target_strike = signal.get("strike")
    if target_strike is None:
        target_strike = round(structure["entry_spot"] / STEP) * STEP
    contract = select_contract(
        connection,
        underlying=signal["underlying"],
        option_type=signal["kind"],
        target_strike=float(target_strike),
        trade_date=signal["day"],
        expiry=signal.get("expiry"),
    )
    if contract is None:
        base["reason"] = "no_contract"
        return base
    drift = contract.get("strike_drift_pct")
    if drift is not None and float(drift) > max_strike_drift:
        base["contract"] = contract
        base["reason"] = "strike_drift"
        base["strike_drift_pct"] = drift
        return base

    expiry = str(contract["expiry_date"])
    dte_days = max(0.0, float((datetime.fromisoformat(expiry).date()
                               - datetime.fromisoformat(signal["day"]).date()).days))
    strike = float(contract["strike"])
    iv_info = quote_iv(analytics_path, contract, int(structure["entry_ts_ms"]),
                       skew_ms=skew_ms)
    dte = iv_info.get("dte")
    if dte is None:
        dte = dte_days

    entry_spot = float(structure["entry_spot"])
    exit_spot = float(structure["exit_spot"])
    bs_entry = _bs_premium(entry_spot, strike, dte_days,
                           int(structure["entry_minutes"]), signal["kind"])
    bs_exit = _bs_premium(exit_spot, strike, dte_days,
                          int(structure["exit_minutes"]), signal["kind"])
    bs_gross, bs_cost, bs_net = _pnl(bs_entry, bs_exit, 1)

    trade = {
        "signal": signal,
        "status": "matched",
        "reason": "",
        "contract": contract,
        "day": signal["day"],
        "strategy": signal["strategy"],
        "source": signal["source"],
        "direction": signal["direction"],
        "underlying": signal["underlying"],
        "kind": signal["kind"],
        "strike": strike,
        "expiry": expiry,
        "dte": dte,
        "dte_days": dte_days,
        "iv": iv_info.get("iv"),
        "signal_ts": signal["signal_ts"],
        "entry_ts_ms": structure["entry_ts_ms"],
        "exit_ts_ms": structure["exit_ts_ms"],
        "entry_ts": datetime.fromtimestamp(
            structure["entry_ts_ms"] / 1000.0, IST).isoformat(),
        "exit_ts": datetime.fromtimestamp(
            structure["exit_ts_ms"] / 1000.0, IST).isoformat(),
        "exit_reason": structure["exit_reason"],
        "underlying_entry": entry_spot,
        "underlying_exit": exit_spot,
        "underlying_points": structure["underlying_points"],
        "underlying_source": structure.get("underlying_source"),
        "strike_drift_pct": drift,
        "chain_source": signal.get("chain_source"),
        "pricing": {},
    }

    quotes = load_quotes(connection, contract["contract_id"], signal["day"])
    entry_quote = pick_quote(quotes, structure["entry_ts_ms"],
                             carry_ms=carry_ms, skew_ms=skew_ms)
    exit_quote = pick_quote(quotes, structure["exit_ts_ms"],
                            carry_ms=carry_ms, skew_ms=skew_ms)
    if entry_quote is None or exit_quote is None:
        trade["pricing"]["real"] = {
            "status": "miss",
            "reason": ("no_entry_quote" if entry_quote is None
                       else "no_exit_quote"),
        }
    else:
        entry_prem, exit_prem = entry_quote["ask"], exit_quote["bid"]
        gross, cost, net = _pnl(entry_prem, exit_prem, lots)
        trade["pricing"]["real"] = {
            "status": "matched",
            "entry_premium": entry_prem,
            "exit_premium": exit_prem,
            "entry_bid": entry_quote["bid"],
            "exit_ask": exit_quote["ask"],
            "entry_carried": bool(entry_quote["carried"]),
            "exit_carried": bool(exit_quote["carried"]),
            "gross": gross,
            "costs": cost,
            "net": net,
            "lots": lots,
            "qty": rs.LOT * max(1, int(lots)),
        }

    candles = load_option_candles(connection, contract["contract_id"], signal["day"])
    entry_candle = candles.get(int(structure["entry_ts_ms"]))
    exit_candle = candles.get(int(structure["exit_ts_ms"]))
    if entry_candle is None or exit_candle is None:
        trade["pricing"]["candle"] = {
            "status": "miss",
            "reason": ("no_entry_candle" if entry_candle is None
                       else "no_exit_candle"),
        }
    else:
        entry_prem, exit_prem = entry_candle["high"], exit_candle["low"]
        gross, cost, net = _pnl(entry_prem, exit_prem, lots)
        trade["pricing"]["candle"] = {
            "status": "matched",
            "entry_premium": entry_prem,
            "exit_premium": exit_prem,
            "gross": gross,
            "costs": cost,
            "net": net,
            "lots": lots,
            "qty": rs.LOT * max(1, int(lots)),
            "note": "entry at candle high / exit at candle low (proxy)",
        }

    trade["pricing"]["bs14"] = {
        "status": "matched",
        "entry_premium": bs_entry,
        "exit_premium": bs_exit,
        "gross": bs_gross,
        "costs": bs_cost,
        "net": bs_net,
        "lots": 1,
        "qty": rs.LOT,
        "iv": 14.0,
        "note": "Black-Scholes, 14% IV, intraday theta, one lot",
    }
    return trade


# ---------------------------------------------------------------------------
# Statistics and report
# ---------------------------------------------------------------------------

def _stats(values: Iterable[float],
           stamps: Optional[Iterable[str]] = None) -> Dict[str, Any]:
    values = [float(item) for item in values]
    n = len(values)
    if not n:
        return {"trades": 0, "wins": 0, "losses": 0, "win_rate": 0.0,
                "net": 0.0, "profit_factor": 0.0, "avg": 0.0, "max_dd": 0.0,
                "t": 0.0, "std": 0.0}
    wins = [value for value in values if value > 0]
    losses = [value for value in values if value <= 0]
    gross_profit = sum(wins)
    gross_loss = -sum(losses)
    ordered = values
    if stamps is not None:
        ordered = [value for _, value in
                   sorted(zip(list(stamps), values), key=lambda item: item[0])]
    cumulative = peak = drawdown = 0.0
    for value in ordered:
        cumulative += value
        peak = max(peak, cumulative)
        drawdown = min(drawdown, cumulative - peak)
    mean = sum(values) / n
    std = math.sqrt(sum((value - mean) ** 2 for value in values) / (n - 1)) if n > 1 else 0.0
    t_stat = (mean / (std / math.sqrt(n))) if std > 0 else 0.0
    return {
        "trades": n,
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": len(wins) / n * 100.0,
        "net": sum(values),
        "profit_factor": (gross_profit / gross_loss) if gross_loss else float("inf"),
        "avg": mean,
        "max_dd": drawdown,
        "t": t_stat,
        "std": std,
    }


def _pf(value: float) -> str:
    return "inf" if value == float("inf") else f"{value:.2f}"


def _bucket(value: Optional[float],
            buckets: Sequence[Tuple[float, float]]) -> str:
    if value is None or not math.isfinite(float(value)):
        return "unknown"
    for low, high in buckets:
        if low <= value < high:
            return f"{low:g}-{high:g}" if math.isfinite(high) else f"{low:g}+"
    return "unknown"


def _group_stats(rows: Sequence[Dict[str, Any]], basis: str,
                 key) -> Dict[str, Dict[str, Any]]:
    groups: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for row in rows:
        if row["pricing"].get(basis, {}).get("status") != "matched":
            continue
        groups[str(key(row))].append(row)
    out: Dict[str, Dict[str, Any]] = {}
    for name, group in sorted(groups.items()):
        nets = [item["pricing"][basis]["net"] for item in group]
        out[name] = _stats(nets, [item["entry_ts"] for item in group])
    return out


def build_report(
    graded: Sequence[Dict[str, Any]],
    *,
    signals: Sequence[Dict[str, Any]],
    raw_events: int,
    skipped: Dict[str, int],
    start: Optional[str],
    end: Optional[str],
    source: str,
    archive_path: Path,
    analytics_path: Path,
) -> Dict[str, Any]:
    matched = [row for row in graded if row["status"] == "matched"]
    misses = [row for row in graded if row["status"] != "matched"]
    structure_misses = Counter(
        row.get("reason", "no_trade") for row in misses
        if row.get("reason") in STRUCTURE_REASONS)
    contract_misses = Counter(
        row.get("reason", "no_trade") for row in misses
        if row.get("reason") not in STRUCTURE_REASONS)
    days = sorted({row["signal"]["day"] for row in graded})

    pricing: Dict[str, Any] = {}
    for basis in ("real", "candle", "bs14"):
        rows = [row for row in matched
                if row["pricing"].get(basis, {}).get("status") == "matched"]
        net_stats = _stats([row["pricing"][basis]["net"] for row in rows],
                           [row["entry_ts"] for row in rows])
        gross_stats = _stats([row["pricing"][basis]["gross"] for row in rows],
                             [row["entry_ts"] for row in rows])
        months: Dict[str, float] = defaultdict(float)
        for row in rows:
            months[row["day"][:7]] += row["pricing"][basis]["net"]
        pricing[basis] = {
            "matched": len(rows),
            "match_rate": len(rows) / len(matched) * 100.0 if matched else 0.0,
            "net": net_stats,
            "gross": gross_stats,
            "months": dict(sorted(months.items())),
            "months_positive": sum(1 for value in months.values() if value > 0),
            "months_total": len(months),
            "by_direction": _group_stats(matched, basis,
                                         lambda row: row["direction"]),
            "by_dte": _group_stats(matched, basis,
                                   lambda row: _bucket(row.get("dte"), DTE_BUCKETS)),
            "by_iv": _group_stats(matched, basis,
                                  lambda row: _bucket(row.get("iv"), IV_BUCKETS)),
            "miss_reasons": dict(Counter(
                row["pricing"][basis].get("reason", "no_trade")
                for row in matched
                if row["pricing"][basis]["status"] != "matched").most_common()),
        }

    model_vs_real: Dict[str, Any] = {}
    paired = [row for row in matched
              if row["pricing"].get("real", {}).get("status") == "matched"]
    if paired:
        diffs = [row["pricing"]["real"]["entry_premium"]
                 - row["pricing"]["bs14"]["entry_premium"] for row in paired]
        pnl_diffs = [row["pricing"]["real"]["net"]
                     - row["pricing"]["bs14"]["net"] for row in paired]
        model_vs_real = {
            "n": len(paired),
            "mean_real_ask": sum(row["pricing"]["real"]["entry_premium"]
                                 for row in paired) / len(paired),
            "mean_bs14_entry": sum(row["pricing"]["bs14"]["entry_premium"]
                                   for row in paired) / len(paired),
            "mean_premium_diff": sum(diffs) / len(diffs),
            "mean_abs_premium_diff": sum(abs(value) for value in diffs) / len(diffs),
            "mean_pnl_diff": sum(pnl_diffs) / len(pnl_diffs),
        }

    return {
        "source": source,
        "window": {
            "start": start or (days[0] if days else ""),
            "end": end or (days[-1] if days else ""),
            "sessions": len(days),
        },
        "archive": str(archive_path),
        "analytics": str(analytics_path),
        "signals": {
            "raw_events": raw_events,
            "distinct": len(signals),
            "graded": len(graded),
            "structure_matched": len(matched),
            "structure_misses": dict(structure_misses.most_common()),
            "contract_misses": dict(contract_misses.most_common()),
            "skipped": skipped,
            "sources": dict(Counter(signal["source"] for signal in signals)),
        },
        "pricing": pricing,
        "model_vs_real": model_vs_real,
        "trades": list(graded),
    }


def format_report(report: Dict[str, Any]) -> str:
    lines: List[str] = []
    rule = "-" * 104
    window = report["window"]
    sig = report["signals"]
    lines.append("SMT-TRAP SHADOW SCORER: REAL QUOTES, REAL UNDERLYING EXITS")
    lines.append("=" * 104)
    lines.append(f"Source   : {report['source']}")
    lines.append(f"Archive  : {report['archive']}")
    lines.append(f"Analytics: {report['analytics']}")
    lines.append(f"Window   : {window['start'] or '-'} .. {window['end'] or '-'} "
                 f"({window['sessions']} session(s))")
    lines.append(f"Signals  : {sig['raw_events']} raw rows | {sig['distinct']} distinct | "
                 f"{sig['structure_matched']} structural matches")
    if sig["structure_misses"]:
        reasons = ", ".join(f"{key}={value}"
                            for key, value in sig["structure_misses"].items())
        lines.append(f"           structure misses: {reasons}")
    if sig["contract_misses"]:
        reasons = ", ".join(f"{key}={value}"
                            for key, value in sig["contract_misses"].items())
        lines.append(f"           contract misses: {reasons}")
    if sig["skipped"]:
        reasons = ", ".join(f"{key}={value}" for key, value in sig["skipped"].items())
        lines.append(f"           skipped rows: {reasons}")
    lines.append("")

    lines.append("HYPOTHETICAL PERFORMANCE BY PRICING BASIS (one lot each)")
    lines.append(rule)
    lines.append(f"{'Basis':<12}{'Matched':>9}{'Win%':>7}{'Gross Rs':>14}"
                 f"{'Net Rs':>14}{'PF':>7}{'Avg Rs':>11}{'MaxDD Rs':>13}{'t':>7}")
    for basis, label in (("real", "real ask/bid"), ("candle", "candle proxy"),
                         ("bs14", "BS 14% model")):
        item = report["pricing"][basis]
        net = item["net"]
        gross = item["gross"]
        lines.append(
            f"{label:<12}{item['matched']:>9}{net['win_rate']:>6.1f}%"
            f"{gross['net']:>14,.0f}{net['net']:>14,.0f}"
            f"{_pf(net['profit_factor']):>7}{net['avg']:>11,.0f}"
            f"{net['max_dd']:>13,.0f}{net['t']:>7.2f}"
        )
    lines.append(rule)
    lines.append("The candle proxy is NOT executable (entry at the bar high, exit")
    lines.append("at the bar low).  The BS model is the research expectation, not")
    lines.append("a quote.  Only the real ask/bid row can validate the sleeve.")
    lines.append("")

    real = report["pricing"]["real"]
    lines.append("REAL-QUOTE DETAIL")
    lines.append(rule)
    net = real["net"]
    lines.append(f"Trades {net['trades']} | win {net['win_rate']:.1f}% | "
                 f"net {net['net']:,.0f} | PF {_pf(net['profit_factor'])} | "
                 f"DD {net['max_dd']:,.0f} | t {net['t']:.2f}")
    lines.append(f"Months positive: {real['months_positive']}/{real['months_total']}")
    if real["months"]:
        lines.append("  " + "  ".join(f"{month}:{value:,.0f}"
                                      for month, value in real["months"].items()))
    for heading, key in (("direction", "by_direction"), ("DTE", "by_dte"),
                         ("IV %", "by_iv")):
        groups = real[key]
        if not groups:
            continue
        lines.append(f"By {heading}:")
        for name, item in groups.items():
            lines.append(
                f"  {name:<10} n={item['trades']:>4} win={item['win_rate']:>5.1f}% "
                f"net={item['net']:>10,.0f} PF={_pf(item['profit_factor'])} "
                f"t={item['t']:>5.2f}")
    if real["miss_reasons"]:
        lines.append("Real-quote misses: " + ", ".join(
            f"{key}={value}" for key, value in real["miss_reasons"].items()))
    lines.append("")

    comparison = report["model_vs_real"]
    if comparison:
        lines.append("REAL QUOTE vs BS-14% MODEL (matched pairs)")
        lines.append(rule)
        lines.append(f"n={comparison['n']} | mean real ask "
                     f"{comparison['mean_real_ask']:,.2f} | mean BS14 entry "
                     f"{comparison['mean_bs14_entry']:,.2f}")
        lines.append(f"mean premium diff {comparison['mean_premium_diff']:+,.2f} | "
                     f"mean abs diff {comparison['mean_abs_premium_diff']:,.2f} | "
                     f"mean net-P&L diff {comparison['mean_pnl_diff']:+,.0f}")
        lines.append("")

    lines.append("MISSES")
    lines.append(rule)
    if sig["structure_misses"]:
        lines.append("underlying structure:")
        for reason, count in sig["structure_misses"].items():
            lines.append(f"{count:>5}  {reason}")
    if sig["contract_misses"]:
        lines.append("contract/archive:")
        for reason, count in sig["contract_misses"].items():
            lines.append(f"{count:>5}  {reason}")
    if not sig["structure_misses"] and not sig["contract_misses"]:
        lines.append("(none)")
    lines.append("")
    lines.append("A structural miss means the signal could not be resolved on the")
    lines.append("underlying bars.  A contract miss means the archive lacked the")
    lines.append("contract or quote, not that the signal was invalid.  Report misses;")
    lines.append("never silently drop them.")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--log", type=Path, default=DEFAULT_LOG)
    parser.add_argument("--archive", type=Path, default=None)
    parser.add_argument("--analytics", type=Path, default=None)
    parser.add_argument("--strategies", nargs="+", default=["smt_trap"],
                        help="shadow sleeves to score (default: smt_trap)")
    parser.add_argument("--start", default=None, help="first IST signal date")
    parser.add_argument("--end", default=None, help="last IST signal date")
    parser.add_argument("--max-strike-drift", type=float, default=0.02)
    parser.add_argument("--quote-carry-ms", type=int, default=360_000)
    parser.add_argument("--quote-clock-skew-ms", type=int, default=5_000)
    parser.add_argument("--lots", type=int, default=1,
                        help="normalised lots for the real/candle P&L (default 1)")
    parser.add_argument("--include-test", action="store_true")
    parser.add_argument("--backfill", type=int, default=0, metavar="DAYS",
                        help="synthesise signals from the last N cached sessions")
    parser.add_argument("--scan-start", type=int, default=RESEARCH_SCAN_START_BAR,
                        help=f"backfill scan start bar (default {RESEARCH_SCAN_START_BAR}; "
                             f"{HONEST_SCAN_START_BAR} is the 09:45 gate)")
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument("--json", type=Path, default=None)
    args = parser.parse_args(argv)

    archive = args.archive or default_archive_path()
    analytics = args.analytics or default_analytics_path(archive)

    if args.backfill:
        signals = backfill_signals(days=args.backfill, scan_start=args.scan_start)
        raw_events = len(signals)
        skipped: Dict[str, int] = {}
        source = (f"backfill ({args.backfill} cached sessions, "
                  f"scan from bar {args.scan_start})")
    else:
        records = load_records(args.log, include_test=args.include_test)
        signals, raw_events, skipped = build_shadow_signals(
            records, strategies=args.strategies,
            start=args.start, end=args.end)
        source = f"ledger ({args.log})"

    spot_book = SpotBook(analytics)
    graded: List[Dict[str, Any]] = []
    if signals:
        connection = sqlite3.connect(str(archive))
        connection.row_factory = sqlite3.Row
        try:
            for signal in signals:
                graded.append(grade_signal(
                    signal, spot_book, connection, analytics,
                    max_strike_drift=args.max_strike_drift,
                    carry_ms=args.quote_carry_ms,
                    skew_ms=args.quote_clock_skew_ms,
                    lots=max(1, args.lots),
                ))
        finally:
            connection.close()

    report = build_report(
        graded,
        signals=signals,
        raw_events=raw_events,
        skipped=skipped,
        start=args.start,
        end=args.end,
        source=source,
        archive_path=archive,
        analytics_path=analytics,
    )
    print(format_report(report))

    if args.verbose:
        for row in graded:
            print(json.dumps({
                "day": row["signal"]["day"],
                "direction": row["signal"]["direction"],
                "status": row["status"],
                "reason": row.get("reason") or "",
                "exit_reason": (row.get("exit_reason") if row["status"] == "matched"
                                else None),
                "underlying_points": (round(row["underlying_points"], 2)
                                      if row["status"] == "matched" else None),
                "pricing": {basis: {"status": payload.get("status"),
                                    "net": round(payload.get("net", 0.0), 2),
                                    "reason": payload.get("reason")}
                            for basis, payload in row["pricing"].items()},
            }, default=str))

    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(json.dumps(report, indent=2, default=str),
                             encoding="utf-8")
        print(f"\nSaved JSON: {args.json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
