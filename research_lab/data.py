"""Index candles: storage, loading, and a Kite puller.

The research lab needs one thing the options archive does not contain: the
index series itself (NIFTY 50 / NIFTY BANK / SENSEX 5-minute bars).  That
comes from Kite historical data and is stored in `research/index.sqlite3`, so
a backtest never touches the network.

Token note: Kite access tokens expire every morning.  The puller says so
plainly instead of returning a confusing empty result.
"""
from __future__ import annotations

import json
import os
import sqlite3
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional

import pandas as pd

IST = timezone(timedelta(hours=5, minutes=30))

# NSE cash-index instrument tokens. SENSEX is on BSE; override with --token if
# BSE renumbers it.
INDEX_TOKENS = {
    "NIFTY": 256265,
    "BANKNIFTY": 260105,
    "SENSEX": 265,
    "INDIAVIX": 264969,
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS index_bars (
    symbol TEXT NOT NULL,
    interval TEXT NOT NULL,
    ts_ms INTEGER NOT NULL,
    open REAL, high REAL, low REAL, close REAL, volume REAL,
    PRIMARY KEY (symbol, interval, ts_ms)
);
CREATE INDEX IF NOT EXISTS idx_bars_symbol_ts ON index_bars(symbol, ts_ms);
"""


# ------------------------------------------------------------------- storage
def ensure(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.executescript(SCHEMA)
    return con


def load(path: Path, symbol: str, interval: str = "5minute") -> pd.DataFrame:
    """Bars as a DataFrame indexed by IST timestamp, sorted, one row per bar."""
    p = Path(path)
    if not p.exists():
        raise SystemExit(f"{p} not found - run: python -m research_lab download")
    con = sqlite3.connect(p)
    try:
        df = pd.read_sql_query(
            "SELECT ts_ms, open, high, low, close, volume FROM index_bars "
            "WHERE symbol = ? AND interval = ? ORDER BY ts_ms",
            con, params=(symbol.upper(), interval))
    finally:
        con.close()
    if df.empty:
        raise SystemExit(
            f"no {symbol} {interval} bars in {p} - run: "
            f"python -m research_lab download --symbols {symbol}")
    df["ts"] = pd.to_datetime(df["ts_ms"], unit="ms", utc=True).dt.tz_convert(IST)
    df = df.drop(columns=["ts_ms"]).set_index("ts").sort_index()
    df["date"] = df.index.date
    return df


def coverage(path: Path) -> List[Dict[str, object]]:
    con = sqlite3.connect(path)
    try:
        rows = con.execute(
            "SELECT symbol, interval, COUNT(*), MIN(ts_ms), MAX(ts_ms) "
            "FROM index_bars GROUP BY symbol, interval ORDER BY symbol").fetchall()
    finally:
        con.close()
    out = []
    for symbol, interval, n, lo, hi in rows:
        out.append({
            "symbol": symbol, "interval": interval, "bars": n,
            "from": datetime.fromtimestamp(lo / 1000, IST).date().isoformat(),
            "to": datetime.fromtimestamp(hi / 1000, IST).date().isoformat(),
        })
    return out


def import_spot(analytics: Path, path: Path) -> Dict[str, int]:
    """Copy `spot_bars` from an analytics build into the index store.

    This is how the lab starts working before a Kite history pull: the archive's
    analytics build already carries the index bars the option snapshots were
    joined against, and they are the same 5-minute series.
    """
    src = sqlite3.connect(f"file:{str(analytics).replace(chr(92), '/')}?mode=ro", uri=True)
    con = ensure(path)
    written: Dict[str, int] = {}
    try:
        rows = src.execute(
            "SELECT underlying, timestamp_ms, open, high, low, close FROM spot_bars "
            "ORDER BY underlying, timestamp_ms").fetchall()
    finally:
        src.close()
    for symbol, ts_ms, o, h, l, c in rows:
        con.execute(
            "INSERT OR REPLACE INTO index_bars "
            "(symbol, interval, ts_ms, open, high, low, close, volume) "
            "VALUES (?,?,?,?,?,?,?,NULL)",
            (symbol.upper(), "5minute", int(ts_ms), float(o), float(h),
             float(l), float(c)))
        written[symbol.upper()] = written.get(symbol.upper(), 0) + 1
    con.commit()
    con.close()
    return written


# -------------------------------------------------------------------- Kite
def _creds() -> tuple[str, str]:
    """api_key + access_token from the environment or /opt/trio/.env."""
    key = os.environ.get("ZERODHA_API_KEY", "").strip()
    token = os.environ.get("ZERODHA_ACCESS_TOKEN", "").strip()
    if key and token:
        return key, token
    env = Path(os.environ.get("TRIO_ENV", "/opt/trio/.env"))
    if env.exists():
        for line in env.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if line.startswith("ZERODHA_API_KEY=") and not key:
                key = line.split("=", 1)[1].strip()
            elif line.startswith("ZERODHA_ACCESS_TOKEN=") and not token:
                token = line.split("=", 1)[1].strip()
    return key, token


def _fetch_range(api_key: str, access: str, token: int, interval: str,
                 start: datetime, end: datetime) -> List[List[object]]:
    q = urllib.parse.urlencode({
        "from": start.strftime("%Y-%m-%d %H:%M:%S"),
        "to": end.strftime("%Y-%m-%d %H:%M:%S"),
        "continuous": 0, "oi": 0,
    })
    url = (f"https://api.kite.trade/instruments/historical/{token}/"
           f"{interval}?{q}")
    req = urllib.request.Request(url, headers={
        "X-Kite-Version": "3",
        "Authorization": f"token {api_key}:{access}",
    })
    with urllib.request.urlopen(req, timeout=30) as resp:
        body = json.loads(resp.read().decode("utf-8", "replace"))
    if body.get("status") != "success":
        raise RuntimeError(f"kite said: {body.get('message') or body}")
    return body.get("data", {}).get("candles", [])


def download(symbols: Iterable[str], days: int, path: Path,
             interval: str = "5minute", tokens: Optional[Dict[str, int]] = None,
             chunk_days: int = 60) -> Dict[str, int]:
    """Upsert index history. Returns {symbol: rows_written}."""
    api_key, access = _creds()
    if not api_key or not access:
        raise SystemExit(
            "no Zerodha credentials: set ZERODHA_API_KEY and "
            "ZERODHA_ACCESS_TOKEN, or run this on the server where "
            "/opt/trio/.env exists")

    table = dict(INDEX_TOKENS)
    table.update(tokens or {})
    con = ensure(path)
    written: Dict[str, int] = {}
    end = datetime.now(IST)
    start_all = end - timedelta(days=days)

    for symbol in [s.upper() for s in symbols]:
        token = table.get(symbol)
        if token is None:
            raise SystemExit(f"unknown symbol {symbol}; known: {', '.join(table)}")
        rows = 0
        cursor = start_all
        while cursor < end:
            chunk_end = min(cursor + timedelta(days=chunk_days), end)
            try:
                candles = _fetch_range(api_key, access, token, interval,
                                       cursor, chunk_end)
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", "replace")[:200]
                if exc.code in (401, 403):
                    raise SystemExit(
                        "Kite rejected the token (HTTP %s). Access tokens expire "
                        "every morning - refresh it first:\n  sudo trio-token\n"
                        "then re-run the download.\n%s" % (exc.code, detail))
                raise SystemExit(f"HTTP {exc.code} for {symbol}: {detail}")
            payload = [(symbol, interval, int(pd.Timestamp(c[0]).timestamp() * 1000),
                        float(c[1]), float(c[2]), float(c[3]), float(c[4]),
                        float(c[5] if len(c) > 5 else 0)) for c in candles]
            con.executemany(
                "INSERT OR REPLACE INTO index_bars "
                "(symbol, interval, ts_ms, open, high, low, close, volume) "
                "VALUES (?,?,?,?,?,?,?,?)", payload)
            con.commit()
            rows += len(payload)
            cursor = chunk_end
        written[symbol] = rows
    con.close()
    return written
