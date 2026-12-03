"""What the connector keeps in its volume (ARCH §4.7): never a key, never a token.

- ``tg-state.json``: update counters for catch-up after a restart, the bot's public name.
- ``instance.lock``: held while the service runs, so a second copy of the same instance
  refuses to start (two processes on one Telegram session get the session killed).
- ``cache.sqlite3``: plain-text messages of the chats the owner opted in for search
  (documented in the threat model, ARCH §6.1). Bounded by rows; oldest go first.
"""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from selfmcp_tg.adapter import Message

try:  # POSIX only; the run container is Linux
    import fcntl
except ImportError:  # pragma: no cover - Windows dev machines
    fcntl = None  # type: ignore[assignment]

CACHE_MAX_ROWS = 200_000
TEXT_MAX = 4096


class StateFile:
    def __init__(self, path: Path) -> None:
        self.path = path

    def load(self) -> dict[str, Any]:
        try:
            data = json.loads(self.path.read_text())
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def save(self, data: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, sort_keys=True))
        tmp.replace(self.path)

    def update(self, **values: Any) -> None:
        self.save({**self.load(), **values})


class AlreadyRunning(RuntimeError):
    pass


class InstanceLock:
    """Advisory lock on a file in the state volume, released when the process ends."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._fd: int | None = None

    def acquire(self) -> None:
        if self._fd is not None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        if fcntl is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                os.close(fd)
                raise AlreadyRunning(
                    "another copy of this Telegram instance is already running") from None
        self._fd = fd

    def release(self) -> None:
        if self._fd is not None:
            os.close(self._fd)  # closing the descriptor drops the lock
            self._fd = None


class MessageCache:
    def __init__(self, path: Path | None, *, max_rows: int = CACHE_MAX_ROWS) -> None:
        if path is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path) if path is not None else ":memory:")
        self.max_rows = max_rows
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS message (chat_id INTEGER NOT NULL, id INTEGER NOT NULL,"
            " chat_title TEXT NOT NULL, chat_kind TEXT NOT NULL, sender_id INTEGER NOT NULL,"
            " sender_name TEXT NOT NULL, text TEXT NOT NULL, folded TEXT NOT NULL,"
            " date INTEGER NOT NULL, outgoing INTEGER NOT NULL, reply_to INTEGER,"
            " PRIMARY KEY (chat_id, id))")
        self.db.execute("CREATE INDEX IF NOT EXISTS message_date ON message (date)")
        self.db.commit()

    def add(self, messages: Iterable[Message]) -> int:
        rows = [(m.chat_id, m.id, m.chat_title[:200], m.chat_kind, m.sender_id,
                 m.sender_name[:200], m.text[:TEXT_MAX], m.text[:TEXT_MAX].casefold(),
                 m.date, int(m.outgoing), m.reply_to) for m in messages]
        if not rows:
            return 0
        self.db.executemany("INSERT OR REPLACE INTO message VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                            rows)
        over = self.count() - self.max_rows
        if over > 0:
            self.db.execute("DELETE FROM message WHERE rowid IN (SELECT rowid FROM message "
                            "ORDER BY date ASC, id ASC LIMIT ?)", (over,))
        self.db.commit()
        return len(rows)

    def count(self, chat_id: int | None = None) -> int:
        if chat_id is None:
            return int(self.db.execute("SELECT count(*) FROM message").fetchone()[0])
        return int(self.db.execute("SELECT count(*) FROM message WHERE chat_id = ?",
                                   (chat_id,)).fetchone()[0])

    def search(self, query: str, *, chat_ids: Iterable[int], limit: int) -> list[Message]:
        ids = sorted(set(chat_ids))
        if not ids:
            return []
        like = "%" + query.casefold().replace("\\", "\\\\").replace("%", "\\%") \
            .replace("_", "\\_") + "%"
        marks = ",".join("?" * len(ids))
        sql = ("SELECT chat_id, id, chat_title, chat_kind, sender_id, sender_name, text, date,"  # noqa: S608
               " outgoing, reply_to FROM message WHERE chat_id IN (" + marks + ")"
               " AND folded LIKE ? ESCAPE '\\' ORDER BY date DESC, id DESC LIMIT ?")
        cur = self.db.execute(sql, (*ids, like, limit))  # only "?" marks are spliced in
        return [Message(id=r[1], chat_id=r[0], chat_title=r[2], chat_kind=r[3], sender_id=r[4],
                        sender_name=r[5], text=r[6], date=r[7], outgoing=bool(r[8]),
                        reply_to=r[9]) for r in cur]

    def forget_chat(self, chat_id: int) -> None:
        self.db.execute("DELETE FROM message WHERE chat_id = ?", (chat_id,))
        self.db.commit()

    def keep_only(self, chat_ids: Iterable[int]) -> int:
        """Delete every chat the owner no longer opted in. Returns the rows removed."""
        keep = set(chat_ids)
        gone = [r[0] for r in self.db.execute("SELECT DISTINCT chat_id FROM message")
                if r[0] not in keep]
        before = self.db.total_changes
        for chat_id in gone:
            self.db.execute("DELETE FROM message WHERE chat_id = ?", (chat_id,))
        self.db.commit()
        return self.db.total_changes - before

    def close(self) -> None:
        self.db.close()
