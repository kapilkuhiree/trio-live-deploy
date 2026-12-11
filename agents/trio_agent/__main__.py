"""Entry point: python3 -m trio_agent [serve|check|rules|selftest]."""
from __future__ import annotations

import sys
from pathlib import Path

from .bot import Agent, main as serve
from .config import Config
from .llm import probe
from .tg import Telegram, TelegramError
from . import tools


def check() -> int:
    """Read-only health check - safe to run any time, changes nothing."""
    cfg = Config()
    print(f"home        : {cfg.home}")
    print(f"data dir    : {cfg.data_dir}")
    print(f"rules       : {cfg.rules}")
    print(f"chats       : {sorted(cfg.allowed_chats) or 'NONE (bot will refuse all)'}")
    print(f"providers   : {[p['name'] for p in cfg.providers] or 'none (commands only)'}")
    print(f"token       : {'set' if cfg.bot_token else 'MISSING'}"
          f"{' (shared with alerts!)' if cfg.token_is_shared and cfg.bot_token else ''}")
    if cfg.bot_token:
        try:
            me = Telegram(cfg.bot_token).whoami()
            print(f"bot         : @{me.get('username')} ok")
        except TelegramError as exc:
            print(f"bot         : FAILED {exc}")
    print("\ntools:")
    print(tools.describe())
    print("\nsudo grants actually installed:")
    try:
        rules = Path("/etc/sudoers.d/trio-agent").read_text().splitlines()
    except OSError as exc:
        print(f"  (not readable as this user: {type(exc).__name__} - run "
              f"'sudo cat /etc/sudoers.d/trio-agent')")
        rules = []
    for line in rules:
        if line.strip() and not line.lstrip().startswith("#"):
            print("  " + line.strip())
    return 0


def selftest() -> int:
    """Exercise the tool layer without touching the broker."""
    failures = 0
    for name, args in (("help", {}), ("read", {"name": "market"})):
        result = tools.invoke(name, args)
        flag = "ok  " if result.ok else "FAIL"
        if not result.ok:
            failures += 1
        first = result.text.splitlines()[0] if result.text else ""
        print(f"{flag} {name:<6} {first[:90]}")
    for name in ("flatten", "arm", "probe"):
        tool = tools.TOOLS[name]
        print(f"gate {name:<6} tier={tool.tier} "
              f"{'needs YES' if tool.tier == tools.CONFIRM else 'NO CONFIRM!'}")
    return 1 if failures else 0


def nettest() -> int:
    """Web tools: one fetch, one search, and two refusals that must hold."""
    failures = 0
    for label, args, want_ok in (
        ("fetch varsity", {"url": "https://varsity.zerodha.com"}, True),
        ("search", {"q": "opening range breakout nifty options"}, True),
        ("refuse localhost", {"url": "http://127.0.0.1:22/"}, False),
        ("refuse metadata", {"url": "http://169.254.169.254/latest/meta-data/"}, False),
    ):
        result = tools.invoke("fetch" if label.startswith(("fetch", "refuse")) else "search",
                              args)
        good = result.ok == want_ok
        failures += 0 if good else 1
        first = result.text.splitlines()[0] if result.text else ""
        detail = result.text.splitlines()[-1] if result.text else ""
        print(f"{'ok  ' if good else 'FAIL'} {label:<18} {first[:60]}")
        if label.startswith("refuse"):
            print(f"     {detail[:90]}")
    return 1 if failures else 0


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    cmd = argv[0] if argv else "serve"
    if cmd in ("serve", "run"):
        return serve()
    if cmd == "check":
        return check()
    if cmd == "selftest":
        return selftest()
    if cmd == "net":
        return nettest()
    if cmd == "rules":
        cfg = Config()
        for key, value in cfg.rules.items():
            print(f"{key} = {value}")
        return 0
    if cmd == "llm":
        cfg = Config()
        if "--limits" in argv:
            from .llm import limits
            limits(cfg.providers)
            return 0
        probe(cfg.providers)
        return 0
    if cmd == "ask":
        from .llm import LLM
        from datetime import date
        from .store import Store

        cfg = Config()
        llm = LLM(cfg.providers, Store(cfg.db_path), lambda: date.today().isoformat())
        prompt = " ".join(argv[1:]) or "Say OK"
        print(llm.chat([{"role": "user", "content": prompt}]))
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
