"""The complete tool surface.  Nothing outside this file can be executed.

Each tool is a fixed argument vector built from constants plus validated
numbers - never a shell string, never model-supplied text.  Privilege comes
from /etc/sudoers.d/trio-agent, which lists exactly these binaries.
"""
from __future__ import annotations

import re
import subprocess
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import web

BIN = "/opt/trio/bin"
RO = "trio"      # read-only scripts run as the unprivileged app user
RW = "root"      # scripts that change service state or touch the broker

AUTO = "auto"        # runs immediately
CONFIRM = "confirm"  # needs a "YES" from the operator

READ_TARGETS = ("config", "market", "state", "plan", "scan", "positions")


@dataclass
class Result:
    ok: bool
    text: str


@dataclass
class Tool:
    name: str
    summary: str
    tier: str
    timeout: int
    user: str
    argv: Optional[Callable[[Dict[str, Any]], List[str]]] = None
    args_help: str = ""
    # Long by nature (a full market scan).  Runs in the background so /flatten
    # can never queue behind it.  Everything else answers inline.
    background: bool = False
    # In-process tool: runs as the agent user, no sudo, no subprocess.  Used
    # for things that do not belong in the sudoers surface (web read).
    local: Optional[Callable[[Dict[str, Any]], str]] = None
    # filled in by the dispatcher so audit rows carry the real command line
    last_argv: List[str] = field(default_factory=list)


def _sudo(user: str, script: str, *args: str) -> List[str]:
    return ["/usr/bin/sudo", "-n", "-u", user, f"{BIN}/{script}", *args]


def _status(_: Dict[str, Any]) -> List[str]:
    return _sudo(RO, "trio-status")


def _logs(args: Dict[str, Any]) -> List[str]:
    n = args.get("lines", 80)
    if not isinstance(n, int) or isinstance(n, bool):
        raise ValueError("lines must be an integer")
    n = max(1, min(500, n))
    return _sudo(RO, "trio-logs", str(n))


def _read(args: Dict[str, Any]) -> List[str]:
    name = str(args.get("name", "")).lower().strip()
    if name not in READ_TARGETS:
        raise ValueError(f"name must be one of {', '.join(READ_TARGETS)}")
    return _sudo(RO, "trio-read", name)


def _help(_: Dict[str, Any]) -> List[str]:
    return _sudo(RO, "trio-help")


def _dryrun(_: Dict[str, Any]) -> List[str]:
    return _sudo(RO, "trio-dryrun")


def _flatten(_: Dict[str, Any]) -> List[str]:
    return _sudo(RW, "trio-flatten")


def _arm(_: Dict[str, Any]) -> List[str]:
    return _sudo(RW, "trio-live-on")


def _disarm(_: Dict[str, Any]) -> List[str]:
    return _sudo(RW, "trio-live-off")


def _probe(_: Dict[str, Any]) -> List[str]:
    return _sudo(RW, "trio-probe")


def _timer(args: Dict[str, Any]) -> List[str]:
    state = str(args.get("state", "")).lower().strip()
    if state not in ("on", "off"):
        raise ValueError("state must be on or off")
    return _sudo(RW, "trio-timer", state)


RESEARCH_SYMBOLS = ("NIFTY", "BANKNIFTY")
RESEARCH_MODES = ("status", "digest", "verify", "sync")


def _symbol(args: Dict[str, Any]) -> str:
    symbol = str(args.get("symbol", "NIFTY")).upper().strip()
    if symbol not in RESEARCH_SYMBOLS:
        raise ValueError(f"symbol must be one of {', '.join(RESEARCH_SYMBOLS)}")
    return symbol


def _research(args: Dict[str, Any]) -> List[str]:
    mode = str(args.get("mode", "status")).lower().strip()
    if mode not in RESEARCH_MODES:
        raise ValueError(f"mode must be one of {', '.join(RESEARCH_MODES)}")
    argv = [mode]
    if mode == "verify":
        argv += ["--symbol", _symbol(args)]
    return _sudo(RO, "trio-research", *argv)


def _sweep(args: Dict[str, Any]) -> List[str]:
    symbol = _symbol(args)
    templates = str(args.get("templates", "all")).lower().strip()
    if not re.fullmatch(r"[a-z_]+(,[a-z_]+)*", templates):
        raise ValueError("templates must look like all, orb, or orb,range_fade")
    configs = args.get("configs", 150)
    if isinstance(configs, bool) or not isinstance(configs, int):
        raise ValueError("configs must be an integer")
    configs = max(10, min(2000, configs))
    return _sudo(RO, "trio-research", "sweep", "--symbol", symbol,
                 "--templates", templates, "--configs", str(configs))


TOOLS: Dict[str, Tool] = {t.name: t for t in [
    Tool("status", "server time, timer state, egress IP, armed?, full preflight",
         AUTO, 240, RO, _status),
    Tool("logs", "today's trading log + systemd journal",
         AUTO, 90, RO, _logs, '{"lines": 200}'),
    Tool("read", f"read a whitelisted file: {', '.join(READ_TARGETS)}",
         AUTO, 60, RO, _read, '{"name": "config"}'),
    Tool("help", "the operator command list",
         AUTO, 30, RO, _help),
    Tool("dryrun", "full signal scan for today; places NO orders (slow, 2-5 min)",
         CONFIRM, 900, RO, _dryrun, "", True),
    Tool("disarm", "disarm live orders -> preflight-only mode (safe, immediate)",
         AUTO, 120, RW, _disarm),
    Tool("flatten", "EMERGENCY square off every open position, now",
         CONFIRM, 600, RW, _flatten),
    Tool("arm", "ARM real orders for the next scheduled session",
         CONFIRM, 120, RW, _arm),
    Tool("probe", "place one far 1-lot LIMIT order and cancel it, to prove the IP is whitelisted",
         CONFIRM, 300, RW, _probe, None),
    Tool("timer", "enable or disable the 09:10 weekday timer",
         CONFIRM, 120, RW, _timer, '{"state": "on"}'),
    Tool("research", "research lab: data status, digest, or verify the best rows on real premiums",
         AUTO, 300, RO, _research, '{"mode": "digest", "symbol": "NIFTY"}'),
    Tool("sweep", "run a parameter sweep in the research lab (CPU heavy; never places orders)",
         CONFIRM, 3600, RO, _sweep,
         '{"symbol": "NIFTY", "templates": "all", "configs": 150}', True),
    Tool(name="search", tier=AUTO, timeout=60, user="agent",
         summary="search the web (Tavily key, else weaker keyless engines)",
         args_help='{"q": "orb nifty options", "n": 5}', local=web.search),
    Tool(name="fetch", tier=AUTO, timeout=60, user="agent",
         summary="fetch one URL and return it as plain text",
         args_help='{"url": "https://varsity.zerodha.com"}', local=web.fetch),
]}

# Tools the language model is allowed to request.  Anything else it names is
# rejected before execution, so a crafted prompt cannot reach _flatten directly.
LLM_TOOLS = ("status", "logs", "read", "help", "timer", "arm", "disarm",
             "flatten", "probe", "dryrun", "search", "fetch", "research",
             "sweep")


class ToolError(RuntimeError):
    pass


ENV = {
    "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
    "LANG": "C.UTF-8",
    "TZ": "Asia/Kolkata",
    "PYTHONIOENCODING": "utf-8",
}

# Tools slower than this are started in the background so the bot keeps
# answering (in particular, /flatten must never wait behind a dry run).
ASYNC_AFTER = 120


@dataclass
class Job:
    tool: Tool
    proc: subprocess.Popen
    started: float
    chat_id: str = ""


def spawn(name: str, args: Optional[Dict[str, Any]], chat_id: str = "") -> Job:
    tool = TOOLS.get(name)
    if tool is None:
        raise ToolError(f"unknown tool {name!r}")
    if tool.local is not None:
        raise ToolError(f"{name} runs inline, it cannot be backgrounded")
    argv = tool.argv(args or {})
    tool.last_argv = argv
    proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, env=ENV)
    return Job(tool, proc, time.time(), chat_id)


def poll(job: Job) -> Optional[Result]:
    """Return a Result once the job finished, else None (killing stragglers)."""
    rc = job.proc.poll()
    if rc is None:
        if time.time() - job.started > job.tool.timeout:
            job.proc.kill()
            return Result(False, f"{job.tool.name} timed out after {job.tool.timeout}s")
        return None
    out, err = job.proc.communicate()
    body = ((out or "") + (err or "")).strip()
    head = f"[{job.tool.name} exit={rc} {time.time()-job.started:.1f}s]"
    return Result(rc == 0, f"{head}\n{body}" if body else head)


def invoke(name: str, args: Optional[Dict[str, Any]] = None, *,
           timeout_scale: float = 1.0) -> Result:
    tool = TOOLS.get(name)
    if tool is None:
        raise ToolError(f"unknown tool {name!r}")
    if tool.local is not None:
        started = time.time()
        try:
            text = tool.local(args or {})
        except Exception as exc:                     # noqa: BLE001 - report it
            took = time.time() - started
            return Result(False, f"[{name} failed {took:.1f}s]\n{exc}")
        took = time.time() - started
        return Result(True, f"[{name} ok {took:.1f}s]\n{text}")
    argv = tool.argv(args or {})
    tool.last_argv = argv
    started = time.time()
    try:
        proc = subprocess.run(
            argv, capture_output=True, text=True, timeout=tool.timeout * timeout_scale,
            env=ENV,
        )
    except subprocess.TimeoutExpired as exc:
        out = (exc.stdout or b"")
        if isinstance(out, bytes):
            out = out.decode("utf-8", "replace")
        return Result(False, f"timed out after {tool.timeout}s\n{out[-1500:]}")
    except FileNotFoundError:
        return Result(False, f"{argv[0]} not found")
    except PermissionError as exc:
        return Result(False, f"permission denied: {exc}")
    took = time.time() - started
    body = ((proc.stdout or "") + (proc.stderr or "")).strip()
    ok = proc.returncode == 0
    head = f"[{name} exit={proc.returncode} {took:.1f}s]"
    return Result(ok, f"{head}\n{body}" if body else head)


def describe(tier: Optional[str] = None) -> str:
    rows = []
    for tool in TOOLS.values():
        if tier and tool.tier != tier:
            continue
        mark = "YES" if tool.tier == CONFIRM else "  -"
        rows.append(f"{mark} {tool.name:<8} {tool.summary}")
    return "\n".join(rows)


def needs_confirm(name: str) -> bool:
    tool = TOOLS.get(name)
    return bool(tool and tool.tier == CONFIRM)


def summarise(name: str, args: Dict[str, Any]) -> str:
    """Human sentence for the confirmation prompt."""
    if name == "flatten":
        return ("FLATTEN every open NIFTY position now.\n"
                "This sends real square-off orders.")
    if name == "arm":
        return ("ARM live orders. The next weekday 09:10 run will trade real money\n"
                "with the ORB-only policy (+30% target, max 2 slots, Rs20k floor).")
    if name == "probe":
        return ("Send ONE real 1-lot far-OTM LIMIT order, then cancel it.\n"
                "Do not run this while a live position is open.")
    if name == "timer":
        state = str(args.get("state", "")).upper()
        return f"Turn the 09:10 weekday timer {state}."
    if name == "dryrun":
        return "Run a full signal scan for today. No orders are placed (2-5 min)."
    if name == "sweep":
        return ("Run a parameter sweep in the research lab. It reads the archive\n"
                "and writes a leaderboard; it cannot place an order. CPU heavy.")
    if name == "research":
        mode = str(args.get("mode", "status")).lower()
        return f"Research lab: {mode}. Read-only."
    return f"Run {name} {args}"
