"""Telegram Bot API over urllib - long polling, no third-party library.

Only three endpoints are used: getMe (startup check), getUpdates (long poll)
and sendMessage.  Nothing listens on a port, so the firewall stays closed.
"""
from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional

API = "https://api.telegram.org/bot{token}/{method}"
MAX_LEN = 3800  # Telegram hard limit is 4096; leave room for the tail marker


class TelegramError(RuntimeError):
    pass


class Telegram:
    def __init__(self, token: str, *, dry: bool = False) -> None:
        if not token:
            raise TelegramError("no bot token configured")
        self.token = token
        self.dry = dry

    # ------------------------------------------------------------------ http
    def _call(self, method: str, payload: Dict[str, Any],
              timeout: int = 30) -> Dict[str, Any]:
        url = API.format(token=self.token, method=method)
        data = json.dumps(payload).encode()
        req = urllib.request.Request(
            url, data=data,
            headers={"Content-Type": "application/json",
                     "User-Agent": "trio-agent/1.0"},
        )
        for attempt in range(3):
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    body = json.loads(resp.read().decode("utf-8", "replace"))
                if not body.get("ok"):
                    raise TelegramError(str(body.get("description"))[:200])
                return body
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", "replace")[:200]
                if exc.code == 429:
                    time.sleep(3 + attempt * 3)
                    continue
                raise TelegramError(f"HTTP {exc.code}: {detail}") from exc
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                if attempt == 2:
                    raise TelegramError(f"network: {exc}") from exc
                time.sleep(2 + attempt * 2)
        raise TelegramError("unreachable")

    # ---------------------------------------------------------------- public
    def whoami(self) -> Dict[str, Any]:
        body = self._call("getMe", {}, timeout=15)
        return body.get("result", {})

    def updates(self, offset: int, timeout: int = 25) -> List[Dict[str, Any]]:
        body = self._call(
            "getUpdates",
            {"offset": offset, "timeout": timeout,
             "allowed_updates": ["message", "edited_message", "callback_query"]},
            timeout=timeout + 15,
        )
        return body.get("result", []) or []

    def send(self, chat_id: str, text: str, reply_markup: Optional[Dict[str, Any]] = None) -> None:
        text = (text or "").strip() or "(empty)"
        for chunk in _chunks(text):
            if self.dry:
                print(f"[dry] -> {chat_id}: {chunk}", file=sys.stderr, flush=True)
                continue
            try:
                payload: Dict[str, Any] = {"chat_id": chat_id, "text": chunk}
                if reply_markup:
                    payload["reply_markup"] = reply_markup
                self._call("sendMessage", payload)
            except TelegramError as exc:
                print(f"send failed: {exc}", file=sys.stderr, flush=True)

    def drain(self, offset: int) -> int:
        """Consume any backlog so a restart does not replay old commands."""
        try:
            body = self._call("getUpdates",
                              {"offset": offset, "timeout": 0, "limit": 100},
                              timeout=20)
        except TelegramError:
            return offset
        for upd in body.get("result", []) or []:
            offset = max(offset, int(upd.get("update_id", 0)) + 1)
        return offset


def _chunks(text: str) -> List[str]:
    if len(text) <= MAX_LEN:
        return [text]
    head = text[: MAX_LEN - 200]
    tail = text[-150:]
    return [f"{head}\n... [truncated {len(text) - len(head) - len(tail)} chars] ...\n{tail}"]


def parse_update(update: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Flatten an update into {chat_id, text, user, msg_id} or None."""
    cq = update.get("callback_query")
    if cq:
        msg = cq.get("message") or {}
        chat = (msg.get("chat") or {})
        chat_id = chat.get("id")
        data = cq.get("data")
        if chat_id is not None and isinstance(data, str):
            return {
                "chat_id": str(chat_id),
                "text": data.strip(),
                "user": ((cq.get("from") or {}).get("username") or ""),
                "msg_id": msg.get("message_id"),
            }
    msg = update.get("message") or update.get("edited_message") or {}
    chat = (msg.get("chat") or {})
    chat_id = chat.get("id")
    text = msg.get("text")
    if chat_id is None or not isinstance(text, str):
        return None
    return {
        "chat_id": str(chat_id),
        "text": text.strip(),
        "user": ((msg.get("from") or {}).get("username") or ""),
        "msg_id": msg.get("message_id"),
    }


def quote(text: str) -> str:
    """URL-encode a value for use inside a markdown-free message."""
    return urllib.parse.quote(text, safe="")
