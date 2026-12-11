"""CLI entry point: python -m research_lab <command>."""
from __future__ import annotations

import argparse
import json
import sys

from . import lab, report
from .templates import TEMPLATES


def _fmt_status(st: dict) -> str:
    lines = [f"home: {st['home']}"]
    for name, info in st["files"].items():
        flag = "ok " if info["exists"] else "MISSING"
        lines.append(f"  {flag} {name:<9} {info['path']}  {info['mb']} MB")
    if st["index"]:
        lines.append("index bars:")
        for row in st["index"]:
            lines.append(f"  {row['symbol']:<10} {row['interval']:<9} "
                         f"{row['bars']:>8,} bars  {row['from']} -> {row['to']}")
    opts = st.get("options", {})
    if opts:
        lines.append(f"implied vol days: {opts.get('iv_days', 0)} "
                     f"({opts.get('iv_first')} -> {opts.get('iv_last')}, "
                     f"last {opts.get('iv_last_value')})")
        lines.append(f"expiries known: {opts.get('expiries', 0)}  "
                     f"lot sizes: {opts.get('lot_size')}")
    leader = st.get("leader")
    if leader:
        lines.append(f"leaderboard: {leader['generated']} {leader['symbol']} "
                     f"{leader['mode']} {leader['configs']} configs {leader['counts']}")
        for row in leader["top"]:
            lines.append(f"  {row['template']:<16} score {row['score']:<7} "
                         f"{row['verdict']}")
    else:
        lines.append("leaderboard: none yet")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m research_lab")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status", help="data coverage and last leaderboard")
    sub.add_parser("sync", help="import archive index bars into index.sqlite3")

    d = sub.add_parser("download", help="pull index history from Kite")
    d.add_argument("--symbols", nargs="+", default=["NIFTY"])
    d.add_argument("--days", type=int, default=1825)
    d.add_argument("--interval", default="5minute")

    s = sub.add_parser("sweep", help="run a parameter sweep")
    s.add_argument("--symbol", default="NIFTY")
    s.add_argument("--templates", default="orb",
                   help="comma list, 'all', or a template name")
    s.add_argument("--configs", type=int, default=300,
                   help="random configs per template")
    s.add_argument("--mode", choices=["model", "real"], default="model")
    s.add_argument("--max-seconds", type=float, default=7200.0)
    s.add_argument("--seed", type=int, default=7)
    s.add_argument("--top", type=int, default=5)

    v = sub.add_parser("verify", help="re-run the best rows on real premiums")
    v.add_argument("--symbol", default="NIFTY")
    v.add_argument("--top", type=int, default=3)

    sub.add_parser("digest", help="print the Telegram digest")
    sub.add_parser("report", help="print leaderboard.md")

    args = ap.parse_args(argv)

    if args.cmd == "status":
        print(_fmt_status(lab.status()))
        return 0
    if args.cmd == "sync":
        print(json.dumps(lab.sync_spot(), indent=2))
        return 0
    if args.cmd == "download":
        from . import data
        written = data.download(args.symbols, args.days, lab.INDEX,
                                interval=args.interval)
        print(json.dumps(written, indent=2))
        for row in data.coverage(lab.INDEX):
            print(f"{row['symbol']:<10} {row['bars']:>8,} bars "
                  f"{row['from']} -> {row['to']}")
        return 0
    if args.cmd == "sweep":
        names = (list(TEMPLATES) if args.templates == "all"
                 else [t.strip() for t in args.templates.split(",") if t.strip()])
        board = lab.sweep(symbol=args.symbol, templates=names,
                          configs_per_template=args.configs, mode=args.mode,
                          max_seconds=args.max_seconds, seed=args.seed,
                          top=args.top)
        print(f"tested {board['configs_tested']} configs in {board['seconds']}s")
        print(f"{board['counts']}")
        print()
        print(report.digest(board))
        return 0
    if args.cmd == "verify":
        out = lab.verify(args.symbol, args.top)
        print(json.dumps(out, indent=2))
        return 0
    if args.cmd == "digest":
        print(lab.digest())
        return 0
    if args.cmd == "report":
        path = lab.LEADER_MD
        print(path.read_text(encoding="utf-8") if path.exists()
              else "no leaderboard yet")
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
