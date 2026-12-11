"""Export a compact copy of the options archive (no raw_json payloads).

The full archive is ~3.8 GB, but almost all of that is raw JSON blobs and
rejection audit rows that no backtest reads.  Candles + contracts + quotes is
the research surface, and it fits in tens of megabytes - small enough to push
to the VPS over a home connection.

Usage:
    python scripts/export_archive_slim.py --out D:\\options_slim.sqlite3
    python scripts/export_archive_slim.py --out slim.sqlite3 --underlying NIFTY
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from pathlib import Path


def default_archive() -> Path:
    env = os.environ.get("TRIO_OPTIONS_ARCHIVE_PATH")
    if env:
        return Path(env)
    return Path.home() / "AppData/Local/TRIO/options/options_archive.sqlite3"


TABLES = {
    "contracts": None,          # keep every column
    "candles": ("contract_id", "interval", "timestamp_ms", "timestamp_utc",
                "open", "high", "low", "close", "volume", "open_interest",
                "fetched_at_ms"),
    "quotes": ("quote_id", "contract_id", "observed_at_ms", "observed_at_utc",
               "source_timestamp_raw", "source_timestamp_ms", "bid", "ask",
               "last_price", "volume", "open_interest", "executable"),
}


def export(src: Path, out: Path, underlying: str | None) -> None:
    if not src.exists():
        raise SystemExit(f"archive not found: {src}")
    if out.exists():
        out.unlink()

    db = sqlite3.connect(out)
    db.execute("PRAGMA journal_mode=OFF")
    db.execute("PRAGMA synchronous=OFF")
    db.execute("ATTACH DATABASE ? AS src", (str(src),))

    where = ""
    params: tuple = ()
    if underlying:
        where = (" WHERE contract_id IN "
                 "(SELECT contract_id FROM src.contracts WHERE underlying = ?)")
        params = (underlying.upper(),)

    total = 0
    for table, cols in TABLES.items():
        exists = db.execute(
            "SELECT sql FROM src.sqlite_master WHERE type='table' AND name=?",
            (table,)).fetchone()
        if not exists:
            print(f"  skip {table}: not in source")
            continue
        if cols is None:
            db.execute(exists[0])
            db.execute(f'INSERT INTO "{table}" SELECT * FROM src."{table}"')
        else:
            col_sql = ", ".join(f'"{c}"' for c in cols)
            db.execute(f'CREATE TABLE "{table}" AS SELECT {col_sql} '
                       f'FROM src."{table}"{where} LIMIT 0', params)
            db.execute(f'INSERT INTO "{table}" SELECT {col_sql} '
                       f'FROM src."{table}"{where}', params)
        rows = db.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
        total += rows
        print(f"  {table:<12} {rows:>9,} rows")

    db.execute("CREATE INDEX IF NOT EXISTS idx_candles_cid_ts "
               "ON candles(contract_id, timestamp_ms)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_contracts_lookup "
               "ON contracts(underlying, expiry_date)")
    db.commit()
    db.execute("DETACH DATABASE src")
    db.execute("VACUUM")
    db.close()
    print(f"wrote {out}  {out.stat().st_size/1e6:.1f} MB  ({total:,} rows)")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--src", type=Path, default=default_archive())
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--underlying", help="NIFTY or BANKNIFTY (default: all)")
    args = ap.parse_args(argv)
    export(args.src, args.out, args.underlying)
    return 0


if __name__ == "__main__":
    sys.exit(main())
