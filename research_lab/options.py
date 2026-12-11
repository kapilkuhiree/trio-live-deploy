"""Option-side context: implied vol per day, expiry calendar, lot sizes.

Everything here is read from the two sqlite files the sync step produces, so a
backtest never touches the network:

  research/index.sqlite3              index 5-minute bars (download or imported)
  research/options_analytics.sqlite3  per-contract IV / spot joins (built once)
  research/options_slim.sqlite3       real premiums for verification

The lab prefers real data for every number it can get from the archive and only
falls back to a model for days the archive does not cover.
"""
from __future__ import annotations

import sqlite3
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

IST = timezone(timedelta(hours=5, minutes=30))

# Lot sizes move when the exchange revises contract specs.  These are the 2026
# values; the archive's own `contracts.lot_size` overrides them when present.
LOT_SIZE = {"NIFTY": 75, "BANKNIFTY": 35, "SENSEX": 20, "FINNIFTY": 65}
STRIKE_STEP = {"NIFTY": 50.0, "BANKNIFTY": 100.0, "SENSEX": 100.0, "FINNIFTY": 50.0}
DEFAULT_IV = {"NIFTY": 0.125, "BANKNIFTY": 0.155, "SENSEX": 0.135, "FINNIFTY": 0.145}


def _ro(path: Path) -> sqlite3.Connection:
    if not Path(path).exists():
        raise SystemExit(f"{path} not found - run the sync step first")
    return sqlite3.connect(f"file:{str(path).replace(chr(92), '/')}?mode=ro", uri=True)


# ------------------------------------------------------------------ vol table
def iv_by_day(analytics: Path) -> Dict[Tuple[str, str], float]:
    """{(symbol, 'YYYY-MM-DD'): median near-ATM implied vol}.

    Near-the-money quotes only: deep wings carry a vol premium that would make
    every ATM entry look cheaper than it is.
    """
    out: Dict[Tuple[str, str], float] = {}
    con = _ro(analytics)
    try:
        rows = con.execute(
            "SELECT underlying, "
            "       substr(datetime(observed_at_ms/1000,'unixepoch','+5 hours','+30 minutes'),1,10) d, "
            "       implied_vol "
            "FROM quote_analytics "
            "WHERE implied_vol IS NOT NULL AND implied_vol > 0.02 AND implied_vol < 2.0 "
            "  AND spot > 0 AND strike > 0 "
            "  AND abs(strike - spot) / spot < 0.04")
        buckets: Dict[Tuple[str, str], List[float]] = defaultdict(list)
        for symbol, day, iv in rows:
            if day:
                buckets[(str(symbol).upper(), str(day))].append(float(iv))
        for key, values in buckets.items():
            values.sort()
            out[key] = values[len(values) // 2]
    except sqlite3.OperationalError:
        pass
    finally:
        con.close()
    return out


def weekly_weekday(calendar: Sequence[date]) -> int:
    """The weekday NSE actually expires on in this archive (Tuesday in 2026)."""
    counts: Dict[int, int] = defaultdict(int)
    for day in calendar:
        counts[day.weekday()] += 1
    if not counts:
        return 1
    return max(counts.items(), key=lambda kv: kv[1])[0]


# ------------------------------------------------------- iv from real prices
def iv_from_archive(slim: Path, index_path: Path, symbol: str,
                    sample_clock: str = "11:00") -> Dict[Tuple[str, str], float]:
    """Per-day ATM implied vol inverted from the archive's own premiums.

    The analytics build only covers a couple of days, so this walks the slim
    archive instead: for each session it takes the listed strikes nearest the
    spot, converts the traded premium back to a vol with Black-Scholes, and
    keeps the median.  That is a measurement, not an assumption, and it is the
    single most important input to the pricer.
    """
    from . import blackscholes as bs

    if not Path(slim).exists() or not Path(index_path).exists():
        return {}
    spot_by_key: Dict[Tuple[str, str], float] = {}
    con = sqlite3.connect(index_path)
    try:
        for ts_ms, close in con.execute(
                "SELECT ts_ms, close FROM index_bars WHERE symbol = ? "
                "AND interval = '5minute'", (symbol.upper(),)):
            stamp = datetime.fromtimestamp(ts_ms / 1000, IST)
            spot_by_key[(stamp.date().isoformat(), stamp.strftime("%H:%M"))] = float(close)
    finally:
        con.close()
    if not spot_by_key:
        return {}
    days = sorted({d for d, _ in spot_by_key})
    sample_spot = {}
    for day in days:
        hhmm = min((k[1] for k in spot_by_key if k[0] == day),
                   key=lambda t: abs(_minutes(t) - _minutes(sample_clock)))
        sample_spot[day] = spot_by_key[(day, hhmm)]

    con = _ro(slim)
    buckets: Dict[Tuple[str, str], List[float]] = defaultdict(list)
    try:
        rows = con.execute(
            "SELECT k.strike, k.option_type, k.expiry_date, "
            "       datetime(c.timestamp_ms/1000,'unixepoch','+5 hours','+30 minutes'), "
            "       c.close "
            "FROM candles c JOIN contracts k ON k.contract_id = c.contract_id "
            "WHERE k.underlying = ? AND c.close > 1 AND k.expiry_date IS NOT NULL",
            (symbol.upper(),))
        for strike, kind, expiry, stamp, price in rows:
            stamp = str(stamp)
            day, hhmm = stamp[:10], stamp[11:16]
            spot = sample_spot.get(day)
            if not spot or spot <= 0:
                continue
            strike = float(strike)
            if abs(strike / spot - 1.0) > 0.02:
                continue
            expiry_day = date.fromisoformat(str(expiry)[:10])
            dte = (expiry_day - date.fromisoformat(day)).days
            if dte < 0 or dte > 10:
                continue
            tau = _years(day, expiry_day, hhmm)
            iv = bs.implied_vol(float(price), spot, strike, tau, str(kind))
            if 0.04 < iv < 1.2:
                buckets[(symbol.upper(), day)].append(iv)
    finally:
        con.close()

    out: Dict[Tuple[str, str], float] = {}
    for key, values in buckets.items():
        values.sort()
        out[key] = round(values[len(values) // 2], 4)
    return out


def _minutes(clock: str) -> int:
    hh, mm = clock.split(":")
    return int(hh) * 60 + int(mm)


def _years(day: str, expiry: date, clock: str) -> float:
    remaining = max(0.05, 15.5 - _minutes(clock) / 60.0)
    days = (expiry - date.fromisoformat(day)).days + remaining / 6.5
    return max(days, 0.05) / 365.0


def iv_for(table: Dict[Tuple[str, str], float], symbol: str, day: date,
           fallback: Optional[float] = None) -> float:
    """Archive IV for that exact day, else the median of nearby days, else a
    constant.  Median-of-neighbours is deliberately used instead of "last value"
    so a single stale quote cannot set the vol for a whole year."""
    key = (symbol.upper(), day.isoformat())
    if key in table:
        return table[key]
    near = [v for (sym, _), v in table.items() if sym == symbol.upper()]
    if near:
        near.sort()
        return near[len(near) // 2]
    return fallback or DEFAULT_IV.get(symbol.upper(), 0.14)


# --------------------------------------------------------------- expiry logic
def expiry_calendar(slim: Path) -> List[date]:
    """Every expiry date the archive actually saw, ascending."""
    con = _ro(slim)
    try:
        rows = con.execute(
            "SELECT DISTINCT expiry_date FROM contracts WHERE expiry_date IS NOT NULL "
            "ORDER BY expiry_date").fetchall()
    finally:
        con.close()
    out = []
    for (raw,) in rows:
        try:
            out.append(date.fromisoformat(str(raw)[:10]))
        except ValueError:
            continue
    return out


def next_expiry(calendar: Sequence[date], day: date,
                min_days: int = 1) -> Optional[date]:
    floor = day + timedelta(days=min_days)
    for expiry in calendar:
        if expiry >= floor:
            return expiry
    return None


def lot_size(slim: Path, symbol: str) -> int:
    con = _ro(slim)
    try:
        row = con.execute(
            "SELECT lot_size FROM contracts WHERE underlying = ? "
            "AND lot_size IS NOT NULL ORDER BY first_seen_at_ms DESC LIMIT 1",
            (symbol.upper(),)).fetchone()
    finally:
        con.close()
    return int(row[0]) if row and row[0] else LOT_SIZE.get(symbol.upper(), 75)


# ------------------------------------------------------- real premium lookup
def real_premiums(slim: Path, symbol: str) -> Dict[Tuple[str, str, float, str, str], float]:
    """{(day, expiry, strike, kind, 'HH:MM'): close} for one underlying.

    The archive stores UTC timestamps, so the day and clock are derived in IST
    here - using the raw UTC string silently keeps only 14:45-15:10 IST and
    every real-mode backtest then falls back to the model.  Only session bars
    are kept.  A missing key means "no real print", which the verifier reports
    as a gap instead of silently pricing a model value.
    """
    con = _ro(slim)
    out: Dict[Tuple[str, str, float, str, str], float] = {}
    try:
        rows = con.execute(
            "SELECT k.expiry_date, k.strike, k.option_type, "
            "       datetime(c.timestamp_ms/1000,'unixepoch','+5 hours','+30 minutes'), "
            "       c.close "
            "FROM candles c JOIN contracts k ON k.contract_id = c.contract_id "
            "WHERE k.underlying = ? AND c.close > 1 "
            "  AND k.expiry_date IS NOT NULL",
            (symbol.upper(),))
        for expiry, strike, kind, stamp, close in rows:
            stamp = str(stamp)
            day, clock = stamp[:10], stamp[11:16]
            if not ("09:15" <= clock <= "15:30"):
                continue
            out[(day, str(expiry)[:10], float(strike), kind, clock)] = float(close)
    finally:
        con.close()
    return out
