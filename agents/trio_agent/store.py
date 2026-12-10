"""SQLite persistence: chat history, notes, pending confirmations, audit, quota.

One file, no server, no ORM.  Everything the agent learns or does is written
here, so "what did it do last Tuesday" is answerable after a restart.
"""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS msgs (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id  TEXT NOT NULL,
    role     TEXT NOT NULL,
    content  TEXT NOT NULL,
    ts       REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS msgs_chat ON msgs(chat_id, id DESC);

CREATE TABLE IF NOT EXISTS notes (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id TEXT NOT NULL,
    body    TEXT NOT NULL,
    ts      REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS pending (
    id      TEXT PRIMARY KEY,
    chat_id TEXT NOT NULL,
    tool    TEXT NOT NULL,
    args    TEXT NOT NULL,
    created REAL NOT NULL,
    expires REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS audit (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    ts      REAL NOT NULL,
    chat_id TEXT NOT NULL,
    tool    TEXT NOT NULL,
    args    TEXT NOT NULL,
    status  TEXT NOT NULL,
    detail  TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS quota (
    day      TEXT NOT NULL,
    provider TEXT NOT NULL,
    used     INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (day, provider)
);

CREATE TABLE IF NOT EXISTS kv (
    k TEXT PRIMARY KEY,
    v TEXT NOT NULL
);
"""


class Store:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path), timeout=30)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    # ------------------------------------------------------------------ chat
    def add_msg(self, chat_id: str, role: str, content: str) -> None:
        self.conn.execute(
            "INSERT INTO msgs (chat_id, role, content, ts) VALUES (?,?,?,?)",
            (chat_id, role, content[:8000], time.time()),
        )
        self.conn.commit()

    def history(self, chat_id: str, turns: int) -> List[Dict[str, str]]:
        rows = self.conn.execute(
            "SELECT role, content FROM msgs WHERE chat_id=? ORDER BY id DESC LIMIT ?",
            (chat_id, max(1, turns) * 2),
        ).fetchall()
        return [{"role": r["role"], "content": r["content"]} for r in reversed(rows)]

    def prune(self, keep: int = 400) -> None:
        self.conn.execute(
            "DELETE FROM msgs WHERE id NOT IN "
            "(SELECT id FROM msgs ORDER BY id DESC LIMIT ?)",
            (keep,),
        )
        self.conn.commit()

    # ----------------------------------------------------------------- notes
    def add_note(self, chat_id: str, body: str) -> int:
        cur = self.conn.execute(
            "INSERT INTO notes (chat_id, body, ts) VALUES (?,?,?)",
            (chat_id, body[:2000], time.time()),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def notes(self, limit: int = 20) -> List[sqlite3.Row]:
        return self.conn.execute(
            "SELECT id, body, ts FROM notes ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()

    # --------------------------------------------------------------- pending
    def put_pending(self, pid: str, chat_id: str, tool: str, args: Dict[str, Any],
                    ttl: int) -> None:
        now = time.time()
        self.conn.execute("DELETE FROM pending WHERE chat_id=?", (chat_id,))
        self.conn.execute(
            "INSERT INTO pending (id, chat_id, tool, args, created, expires) "
            "VALUES (?,?,?,?,?,?)",
            (pid, chat_id, tool, json.dumps(args), now, now + ttl),
        )
        self.conn.commit()

    def take_pending(self, chat_id: str) -> Optional[sqlite3.Row]:
        row = self.conn.execute(
            "SELECT * FROM pending WHERE chat_id=? ORDER BY created DESC LIMIT 1",
            (chat_id,),
        ).fetchone()
        self.conn.execute("DELETE FROM pending WHERE chat_id=?", (chat_id,))
        self.conn.commit()
        return row

    def drop_pending(self, chat_id: str) -> None:
        self.conn.execute("DELETE FROM pending WHERE chat_id=?", (chat_id,))
        self.conn.commit()

    # ----------------------------------------------------------------- audit
    def audit(self, chat_id: str, tool: str, args: Any, status: str,
              detail: str = "") -> None:
        self.conn.execute(
            "INSERT INTO audit (ts, chat_id, tool, args, status, detail) "
            "VALUES (?,?,?,?,?,?)",
            (time.time(), chat_id, tool, json.dumps(args)[:500], status,
             detail[:4000]),
        )
        self.conn.commit()

    def audit_tail(self, limit: int = 15) -> List[sqlite3.Row]:
        return self.conn.execute(
            "SELECT ts, tool, args, status FROM audit ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()

    def last_action_ts(self, tool: str) -> float:
        row = self.conn.execute(
            "SELECT MAX(ts) AS ts FROM audit WHERE tool=? AND status='ok'", (tool,)
        ).fetchone()
        return float(row["ts"] or 0.0)

    # ----------------------------------------------------------------- quota
    def quota_used(self, day: str, provider: str) -> int:
        row = self.conn.execute(
            "SELECT used FROM quota WHERE day=? AND provider=?", (day, provider)
        ).fetchone()
        return int(row["used"]) if row else 0

    def quota_bump(self, day: str, provider: str) -> None:
        self.conn.execute(
            "INSERT INTO quota (day, provider, used) VALUES (?,?,1) "
            "ON CONFLICT(day, provider) DO UPDATE SET used = used + 1",
            (day, provider),
        )
        self.conn.commit()

    # -------------------------------------------------------------------- kv
    def get(self, key: str, default: str = "") -> str:
        row = self.conn.execute("SELECT v FROM kv WHERE k=?", (key,)).fetchone()
        return row["v"] if row else default

    def put(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO kv (k, v) VALUES (?,?) "
            "ON CONFLICT(k) DO UPDATE SET v = excluded.v",
            (key, value),
        )
        self.conn.commit()

    def close(self) -> None:
        try:
            self.conn.commit()
            self.conn.close()
        except Exception:
            pass
