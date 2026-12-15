"""Tiny SQLite helper shared by memory, notes, timers and chat history.

    from connor.db import db
    db.ensure_schema("CREATE TABLE IF NOT EXISTS notes(id INTEGER PRIMARY KEY, text TEXT, ts REAL)")
    rows = await db.query("SELECT * FROM notes WHERE id=?", (1,))     # list[dict]
    new_id = await db.execute("INSERT INTO notes(text, ts) VALUES(?,?)", ("hi", time.time()))
    # sync variants for worker threads: db.query_sync / db.execute_sync

One connection guarded by a lock; calls run in a worker thread so the event
loop never blocks on disk.
"""
from __future__ import annotations

import asyncio
import sqlite3
import threading
from pathlib import Path
from typing import Any, Sequence

from . import paths


class Database:
    name = "db"

    def __init__(self, path: Path = paths.DB_PATH):
        self.path = path
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None

    @property
    def conn(self) -> sqlite3.Connection:
        if self._conn is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
        return self._conn

    def ensure_schema(self, sql: str) -> None:
        with self._lock:
            self.conn.executescript(sql)

    def query_sync(self, sql: str, args: Sequence[Any] = ()) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self.conn.execute(sql, args).fetchall()]

    def execute_sync(self, sql: str, args: Sequence[Any] = ()) -> int:
        """Returns lastrowid (inserts) or rowcount (updates/deletes)."""
        with self._lock:
            cur = self.conn.execute(sql, args)
            return cur.lastrowid if sql.lstrip().upper().startswith("INSERT") else cur.rowcount

    async def query(self, sql: str, args: Sequence[Any] = ()) -> list[dict]:
        return await asyncio.to_thread(self.query_sync, sql, args)

    async def execute(self, sql: str, args: Sequence[Any] = ()) -> int:
        return await asyncio.to_thread(self.execute_sync, sql, args)

    # Service protocol
    async def start(self) -> None:
        _ = self.conn

    async def stop(self) -> None:
        with self._lock:
            if self._conn:
                self._conn.close()
                self._conn = None


db = Database()


def create(core) -> Database:
    return db
