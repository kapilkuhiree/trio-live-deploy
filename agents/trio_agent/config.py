"""Configuration: environment, provider list, and the tunable rules file.

Everything here is plain JSON/env so an operator can inspect and edit it over
SSH without a Python session.  Defaults live in code, so a corrupt or missing
rules file degrades to safe values instead of crashing the service.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, List

DEFAULT_HOME = Path("/opt/trio-agent")
ENV_FILE = Path("/etc/trio-agent/agent.env")

# Tunable rules and their hard bounds.  Anything not listed here is NOT
# changeable at runtime - the security boundary (which tools exist, which of
# them need confirmation) is compiled in on purpose.
TUNABLE: Dict[str, tuple] = {
    "max_messages_per_hour": ("int", 5, 200),
    "max_llm_calls_per_day": ("int", 10, 2000),
    "confirm_ttl_seconds": ("int", 60, 3600),
    "action_cooldown_seconds": ("int", 0, 3600),
    "history_turns": ("int", 2, 20),
}

RULE_DEFAULTS: Dict[str, Any] = {
    "max_messages_per_hour": 40,
    "max_llm_calls_per_day": 300,
    "confirm_ttl_seconds": 600,
    "action_cooldown_seconds": 120,
    "history_turns": 8,
}


def _bool_env(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name, "")
    if not raw:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _prime_env() -> None:
    """Load /etc/trio-agent/agent.env for every entry point.

    systemd reads it through EnvironmentFile, but `sudo trio-agent check` does
    not, and a config that looks empty from the CLI is a support nightmare.
    Existing environment variables always win.
    """
    path = Path(os.environ.get("TRIO_AGENT_ENV") or ENV_FILE)
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


class Config:
    def __init__(self, home: Path | None = None) -> None:
        _prime_env()
        self.home = Path(home or os.environ.get("TRIO_AGENT_HOME") or DEFAULT_HOME)
        self.data_dir = self.home / "data"
        self.rules_path = self.data_dir / "rules.json"
        self.db_path = self.data_dir / "agent.sqlite3"
        self.providers_path = self.home / "providers.json"

        # Telegram.  TRIO_AGENT_BOT_TOKEN is preferred: the trading alerts use
        # TELEGRAM_BOT_TOKEN and poll getUpdates for /start joins, so sharing a
        # token makes the two fight over updates (HTTP 409).
        self.bot_token = (
            os.environ.get("TRIO_AGENT_BOT_TOKEN")
            or os.environ.get("TELEGRAM_BOT_TOKEN")
            or ""
        ).strip()
        self.token_is_shared = _bool_env("TRIO_AGENT_SHARED_TOKEN")

        raw_chats = os.environ.get("TRIO_AGENT_CHAT_ID") or os.environ.get(
            "TELEGRAM_CHAT_ID", ""
        )
        self.allowed_chats = {
            part.strip()
            for part in raw_chats.replace(";", ",").split(",")
            if part.strip()
        }

        self.poll_timeout = int(os.environ.get("TRIO_AGENT_POLL_TIMEOUT", "25"))
        self.dry = _bool_env("TRIO_AGENT_DRY")  # log instead of sending
        self.rules = self._load_rules()
        self.providers = self._load_providers()

    # ------------------------------------------------------------------ rules
    def _load_rules(self) -> Dict[str, Any]:
        rules = dict(RULE_DEFAULTS)
        try:
            raw = json.loads(self.rules_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return rules
        except Exception as exc:  # corrupt file must not stop trading support
            print(f"warn: rules.json unreadable ({exc}); using defaults",
                  file=sys.stderr, flush=True)
            return rules
        if not isinstance(raw, dict):
            return rules
        for key, value in raw.items():
            if key in TUNABLE and _valid_rule(key, value):
                rules[key] = value
        return rules

    def save_rules(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.rules_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.rules, indent=2) + "\n", encoding="utf-8")
        tmp.replace(self.rules_path)

    def set_rule(self, key: str, value: Any) -> tuple[bool, str]:
        if key not in TUNABLE:
            return False, f"{key} is not tunable (fixed in code)"
        if not _valid_rule(key, value):
            kind, low, high = TUNABLE[key]
            return False, f"{key} must be {kind} between {low} and {high}"
        self.rules[key] = value
        self.save_rules()
        return True, f"{key} = {value}"

    # -------------------------------------------------------------- providers
    def _load_providers(self) -> List[Dict[str, Any]]:
        """Build the fallback chain from providers.json + environment keys.

        Providers with no key are skipped, so the bot silently runs in
        commands-only mode until a key is added.  An entry may list ``key_envs``
        instead of ``key_env``: each key present becomes its own chain entry
        with its own quota ledger, so three free-tier Gemini keys really do
        buy three times the capacity instead of one.
        """
        try:
            raw = json.loads(self.providers_path.read_text(encoding="utf-8"))
            entries = raw.get("providers", [])
        except FileNotFoundError:
            entries = []
        except Exception as exc:
            print(f"warn: providers.json unreadable ({exc})", file=sys.stderr,
                  flush=True)
            entries = []

        chain: List[Dict[str, Any]] = []
        seen_keys: set = set()
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            env_names = entry.get("key_envs") or [entry.get("key_env", "")]
            keys = [(os.environ.get(name, "") or "").strip()
                    for name in env_names if name]
            keys = [k for k in keys if k and k not in seen_keys]
            if not keys and not entry.get("key_optional"):
                continue
            for i, key in enumerate(keys or ["none"]):
                item = dict(entry)
                item.pop("key_envs", None)
                if i:
                    item["name"] = f"{entry['name']}-{i + 1}"
                item["api_key"] = key
                chain.append(item)
                seen_keys.add(key)
        return chain

    # ---------------------------------------------------------------- helpers
    def describe(self) -> str:
        return (
            f"home={self.home} chats={sorted(self.allowed_chats) or 'NONE'} "
            f"providers={[p['name'] for p in self.providers] or 'none (commands only)'}"
        )


def _valid_rule(key: str, value: Any) -> bool:
    kind, low, high = TUNABLE[key]
    if kind == "int":
        if isinstance(value, bool) or not isinstance(value, int):
            return False
        return low <= value <= high
    return False
