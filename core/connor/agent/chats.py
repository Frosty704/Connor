"""Chats: the user's own talk with Connor, as one current chat plus archived ones.

`chat_log.conv` says which conversation a row belongs to ("general", "discord:<friend>");
`chat_log.chat_id` says which *chat* a general row belongs to. `chats` holds one row per chat:
the current one has `archived` NULL (there is always exactly one), the others hold the time they
were archived and a title (the first thing the user said, trimmed, and the date).

What lives here:
  * the schema and the one-time migration (`ensure`): the column, the table, and every existing
    general row becoming the current chat. It runs once per database connection, is safe to run
    again, and never rewrites any other column;
  * `Chats`, bound to the agent: New chat (archive and start fresh), Continue (an archived chat
    becomes the current one and its text is loaded as the model's context), Delete (a chat, for
    good), and deleting single messages with a short Undo. Deleting is real deletion: the rows are
    gone from `chat_log` (there is no search index over it) and, with `secure_delete`, their bytes
    are zeroed. Undo works from rows held in memory for UNDO_S seconds, never from disk.

Nothing here touches the Memory tab's facts, notes or to-dos.
"""
from __future__ import annotations

import asyncio
import datetime as _dt
import itertools
import json
import logging
import re
import threading
import time
import uuid
from typing import Any

from .. import llm
from ..db import db

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS chats(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT, created REAL, archived REAL
);
"""
UNDO_S = 10.0              # how long a deleted message can be brought back (the toast shows ~8 s)
TITLE_MAX = 60
MAX_IDS = 400

_lock = threading.RLock()
_ready_conn: Any = None    # the connection `ensure` last prepared: a new database (tests) is prepared again
_seq = itertools.count(1)


# --------------------------------------------------------------------------- schema
def migrate() -> None:
    """The column, the table, and existing general rows into the current chat. Idempotent."""
    with _lock:
        db.ensure_schema(SCHEMA)
        cols = {r["name"] for r in db.query_sync("PRAGMA table_info(chat_log)")}
        if "conv" not in cols:                                # (agent/history.py adds it too, the same way)
            db.execute_sync("ALTER TABLE chat_log ADD COLUMN conv TEXT DEFAULT 'general'")
        if "chat_id" not in cols:
            db.execute_sync("ALTER TABLE chat_log ADD COLUMN chat_id INTEGER")
        db.ensure_schema("CREATE INDEX IF NOT EXISTS chat_log_chat ON chat_log(chat_id, ts);")
        cur = current_id()
        db.execute_sync("UPDATE chat_log SET chat_id=? WHERE chat_id IS NULL AND COALESCE(conv,'general')='general'", (cur,))
        try:
            db.execute_sync("PRAGMA secure_delete=ON")      # a deleted message's bytes are zeroed, not just unlinked
        except Exception:                                   # noqa: BLE001
            log.debug("secure_delete not set", exc_info=True)


def ensure() -> None:
    """Prepare the database once per connection. Cheap after that. A database with no chat_log yet
    is left alone (the agent service creates it, then calls this)."""
    global _ready_conn
    conn = db.conn
    if _ready_conn is conn:
        return
    with _lock:
        if _ready_conn is conn:
            return
        if not db.query_sync("SELECT name FROM sqlite_master WHERE type='table' AND name='chat_log'"):
            return
        migrate()
        _ready_conn = conn


def current_id() -> int:
    """The current chat's id (made when there is none)."""
    with _lock:
        rows = db.query_sync("SELECT id FROM chats WHERE archived IS NULL ORDER BY id DESC LIMIT 1")
        if rows:
            return int(rows[0]["id"])
        return int(db.execute_sync("INSERT INTO chats(title, created, archived) VALUES(NULL, ?, NULL)", (time.time(),)))


def chat_cond(chat_id: int | None = None) -> tuple[str, list]:
    """SQL for 'rows of this chat'. None is the current chat, which also owns general rows that have no
    id yet; other conversations' rows (Discord cards) belong to no chat and are never matched."""
    if chat_id is None:
        return "((chat_id = ? OR chat_id IS NULL) AND COALESCE(conv,'general')='general')", [current_id()]
    return "chat_id = ?", [int(chat_id)]


def _count(chat_id: int) -> int:
    cond, args = chat_cond(chat_id if chat_id != current_id() else None)
    return int(db.query_sync(f"SELECT COUNT(*) AS n FROM chat_log WHERE {cond}", args)[0]["n"])


# --------------------------------------------------------------------------- titles
def _date(ts: float) -> str:
    d = _dt.datetime.fromtimestamp(ts).astimezone()
    today = _dt.datetime.now().astimezone()
    return f"{d.day} {d:%b}" + ("" if d.year == today.year else f" {d.year}")


def make_title(chat_id: int) -> str:
    """The first thing the user said, trimmed, and the date it started."""
    cond, args = chat_cond(chat_id if chat_id != current_id() else None)
    row = db.query_sync(f"SELECT text, ts FROM chat_log WHERE {cond} AND role='user' ORDER BY id LIMIT 1", args)
    first = db.query_sync(f"SELECT ts FROM chat_log WHERE {cond} ORDER BY id LIMIT 1", args)
    line = ""
    for ln in str((row[0]["text"] if row else "") or "").splitlines():
        if ln.strip():
            line = re.sub(r"\s+", " ", ln).strip()
            break
    if len(line) > TITLE_MAX:
        line = line[:TITLE_MAX - 1].rstrip() + "…"
    ts = (row[0]["ts"] if row else None) or (first[0]["ts"] if first else None) or time.time()
    return f"{line or 'Chat'} · {_date(float(ts))}"


# --------------------------------------------------------------------------- the model's context
class Turn(list):
    """One committed exchange in the model's context: [user message, assistant message], plus which
    chat_log rows it came from, so deleting a row can take the exchange out of what Connor is sent.
    `reply_id` stays None when no assistant row was logged (a reply that was interrupted): such a turn is
    found by its `turn_id`, but only when `live` (made this session: turn ids restart every session, and
    a turn rebuilt by Continue carries an older session's id)."""

    def __init__(self, items=(), turn_id: str | None = None, user_id: int | None = None, reply_id: int | None = None,
                 live: bool = True):
        super().__init__(items)
        self.turn_id, self.user_id, self.reply_id = turn_id, user_id, reply_id
        self.live = live
        self.seq = next(_seq)


def context_turns(chat_id: int, keep: int) -> list[Turn]:
    """The model's context for a chat that is being continued: its finished exchanges, text only,
    newest `keep`. (The chat view reloads from the log; the model's side starts from this.)"""
    from .service import said_at
    cond, args = chat_cond(chat_id)
    rows = db.query_sync(f"SELECT id, turn_id, role, text, ts FROM chat_log WHERE {cond} "
                         "AND role IN ('user','assistant') ORDER BY id", args)
    out: list[Turn] = []
    pending = None
    for r in rows:
        if r["role"] == "user":
            pending = r
        elif pending is not None and r["turn_id"] == pending["turn_id"]:
            user = {"role": "user", "content": [{"type": "text", "text": pending["text"] or "(no text)"},
                                                {"type": "text", "text": said_at(pending["ts"])}]}
            reply = {"role": "assistant", "content": [{"type": "text", "text": r["text"] or "(no spoken reply)"}]}
            out.append(Turn([user, reply], pending["turn_id"], pending["id"], r["id"], live=False))
            pending = None
    return out[-keep:] if keep > 0 else []


class Chats:
    """The agent's chats: see the module docstring. `agent` is the AgentService."""

    def __init__(self, agent) -> None:
        self.agent = agent
        self.hub = agent.hub
        self.session_start = time.time()          # turn ids restart every session: older rows are told apart by time
        self._stash: dict[str, dict] = {}

    # ------------------------------------------------------------------ helpers
    def keep(self) -> int:
        return max(4, self.agent.core.settings.s.llm.max_history_turns * 2)

    def reset_context(self) -> None:
        a = self.agent
        a.turns.clear()
        a._carried.clear()
        llm.new_conversation()

    def _forget_stash(self, chat_id: int | None = None) -> None:
        for token in [t for t, s in self._stash.items() if chat_id is None or s["chat_id"] == chat_id]:
            self._stash.pop(token, None)

    def _running_turn(self) -> str | None:
        a = self.agent
        task = a._task
        if task is not None and not task.done():
            name = task.get_name() or ""
            return name[5:] if name.startswith("turn-") else None
        return None

    # ------------------------------------------------------------------ listing
    async def listing(self) -> dict:
        def work():
            ensure()
            cur = current_id()
            rows = db.query_sync(
                "SELECT c.id, c.title, c.created, c.archived, "
                "(SELECT COUNT(*) FROM chat_log l WHERE l.chat_id=c.id AND l.role IN ('user','assistant')) AS messages "
                "FROM chats c WHERE c.archived IS NOT NULL ORDER BY c.archived DESC, c.id DESC")
            cond, cargs = chat_cond()
            mine = db.query_sync(f"SELECT COUNT(*) AS n FROM chat_log WHERE {cond} AND role IN ('user','assistant')", cargs)
            return {"current": {"id": cur, "messages": int(mine[0]["n"])},
                    "chats": [{"id": int(r["id"]), "title": r["title"] or make_title(int(r["id"])),
                               "created": r["created"], "archived": r["archived"], "messages": int(r["messages"])}
                              for r in rows]}
        return await asyncio.to_thread(work)

    # ------------------------------------------------------------------ whole chats
    async def new_chat(self) -> dict:
        """Archive the current chat (when it has anything in it) and start a fresh one."""
        await self.agent.cancel(silent=True)

        def work():
            ensure()
            cur = current_id()
            if _count(cur) == 0:
                return cur, None
            title = make_title(cur)
            db.execute_sync("UPDATE chats SET title=?, archived=? WHERE id=?", (title, time.time(), cur))
            return current_id(), cur            # a new current chat is made on the way
        chat_id, archived = await asyncio.to_thread(work)
        self.reset_context()
        await self.hub.emit("chat.cleared", {})
        await self.hub.emit("chat.started", {"chat_id": chat_id, "archived": archived})
        return {"ok": True, "chat_id": chat_id, "archived": archived}

    async def continue_chat(self, chat_id: int) -> dict:
        """An archived chat becomes the current one. The chat you had is archived first (an empty one
        is just dropped), and the model gets the continued chat's exchanges as its context."""
        await self.agent.cancel(silent=True)

        def work():
            ensure()
            row = db.query_sync("SELECT id FROM chats WHERE id=? AND archived IS NOT NULL", (chat_id,))
            if not row:
                return None
            cur = current_id()
            if _count(cur) == 0:
                db.execute_sync("DELETE FROM chats WHERE id=?", (cur,))
            else:
                db.execute_sync("UPDATE chats SET title=?, archived=? WHERE id=?", (make_title(cur), time.time(), cur))
            db.execute_sync("UPDATE chats SET archived=NULL, title=NULL WHERE id=?", (chat_id,))
            return cur
        before = await asyncio.to_thread(work)
        if before is None:
            return {"ok": False, "error": "That chat is gone."}
        self.reset_context()
        self.agent.turns.extend(await asyncio.to_thread(context_turns, chat_id, self.keep()))
        await self.hub.emit("chat.cleared", {})
        await self.hub.emit("chat.started", {"chat_id": chat_id, "archived": before, "continued": True})
        return {"ok": True, "chat_id": chat_id, "archived": before}

    async def delete_chat(self, chat_id: Any) -> dict:
        """Delete a chat for good. The current one empties and a fresh chat carries on; an archived
        one is removed from the list."""
        await self.agent.cancel(silent=True)

        def work():
            ensure()
            cur = current_id()
            target = cur if chat_id in (None, "current") else int(chat_id)
            if target == cur:
                cond, cargs = chat_cond()
                db.execute_sync(f"DELETE FROM chat_log WHERE {cond}", cargs)
                db.execute_sync("UPDATE chats SET title=NULL, created=? WHERE id=?", (time.time(), cur))
                return cur, True
            if not db.query_sync("SELECT id FROM chats WHERE id=? AND archived IS NOT NULL", (target,)):
                return None, False
            db.execute_sync("DELETE FROM chat_log WHERE chat_id=?", (target,))
            db.execute_sync("DELETE FROM chats WHERE id=?", (target,))
            return target, False
        target, was_current = await asyncio.to_thread(work)
        if target is None:
            return {"ok": False, "error": "That chat is gone."}
        self._forget_stash(target)
        if was_current:
            self.reset_context()
            await self.hub.emit("chat.cleared", {})
            await self.hub.emit("chat.started", {"chat_id": target, "archived": None, "deleted": True})
        else:
            await self.hub.emit("chats.changed", {"deleted": target})
        return {"ok": True, "chat_id": target, "current": was_current}

    # ------------------------------------------------------------------ single messages
    def _resolve(self, data: dict) -> list[dict]:
        """The chat_log rows a delete names: by row id (history), or by a turn of this session (live)."""
        cond, cargs = chat_cond()
        cols = "id, turn_id, role, text, meta, ts, conv, chat_id"
        ids = [int(i) for i in (data.get("ids") or []) if str(i).lstrip("-").isdigit()][:MAX_IDS]
        if ids:
            marks = ",".join("?" * len(ids))
            return db.query_sync(f"SELECT {cols} FROM chat_log WHERE id IN ({marks}) AND {cond}",
                                 [*ids, *cargs])
        part = str(data.get("part") or "both")
        if data.get("turn_id"):
            rows = db.query_sync(f"SELECT {cols} FROM chat_log WHERE turn_id=? AND ts>=? AND {cond} "
                                 "ORDER BY id", [str(data["turn_id"]), self.session_start, *cargs])
            if part == "user":
                rows = [r for r in rows if r["role"] == "user"]
            elif part == "reply":
                rows = [r for r in rows if r["role"] != "user"]
            return rows
        if data.get("card_id"):
            rows = db.query_sync(f"SELECT {cols} FROM chat_log WHERE role='card' AND ts>=? AND {cond}",
                                 [self.session_start, *cargs])
            out = []
            for r in rows:
                try:
                    if str((json.loads(r["meta"] or "{}")).get("card_id")) == str(data["card_id"]):
                        out.append(r)
                except ValueError:
                    continue
            return out
        return []

    def _live_turn_ids(self, rows: list[dict], data: dict) -> set[str]:
        """This session's turns whose exchange a delete takes out of the context by turn id: the ones its
        user, tool and error rows belong to (a card is not the answer), and the one a `turn_id` delete
        names for its reply or both halves."""
        out = {str(r["turn_id"]) for r in rows if r["turn_id"] and r["ts"] >= self.session_start and r["role"] != "card"}
        if data.get("turn_id") and not data.get("ids") and str(data.get("part") or "both") != "user":
            out.add(str(data["turn_id"]))
        return out

    async def delete_messages(self, data: dict) -> dict:
        """Delete rows from the current chat and take their exchanges out of the model's context.
        -> {ok, token, ids, count}: the token brings them back for UNDO_S seconds (`undo`)."""
        def find():
            ensure()
            return self._resolve(data), current_id()
        rows, cur = await asyncio.to_thread(find)
        # A reply that was interrupted logs no assistant row, so its context turn has no reply_id: the
        # turn is also found by its turn id (this session's turns only), from the rows deleted with it
        # (its tool rows) or, when it has none, from the turn the delete names.
        turn_ids = self._live_turn_ids(rows, data)
        running = self._running_turn()
        if running and (running in turn_ids or any(r["turn_id"] == running and r["ts"] >= self.session_start for r in rows)):
            return {"ok": False, "error": "Connor is still answering that. Stop it first."}
        ids = [int(r["id"]) for r in rows]
        gone = set(ids)
        removed = [t for t in self.agent.turns
                   if getattr(t, "user_id", None) in gone or getattr(t, "reply_id", None) in gone
                   or (getattr(t, "live", False) and getattr(t, "turn_id", None) in turn_ids)]
        if not rows and not removed:
            return {"ok": False, "error": "Nothing to delete there."}
        if rows:
            def erase():
                marks = ",".join("?" * len(rows))
                db.execute_sync(f"DELETE FROM chat_log WHERE id IN ({marks})", ids)
            await asyncio.to_thread(erase)
        if removed:
            drop = {id(t) for t in removed}          # by identity: two exchanges can read the same
            self.agent.turns[:] = [t for t in self.agent.turns if id(t) not in drop]
        live: dict[str, dict] = {}
        for r in rows:
            if r["turn_id"] and r["ts"] >= self.session_start:
                part = live.setdefault(str(r["turn_id"]), {"turn_id": str(r["turn_id"]), "user": False, "reply": False})
                part["user" if r["role"] == "user" else "reply"] = True
        for t in removed:                           # an interrupted reply with no row: the views still drop what they show
            tid = getattr(t, "turn_id", None)
            if tid and tid in turn_ids and tid not in live:
                live[tid] = {"turn_id": tid, "user": False, "reply": True}
        cards: list[str] = []                       # live system cards (no turn): the chat finds them by card id
        for r in rows:
            if r["role"] == "card" and not r["turn_id"] and r["ts"] >= self.session_start:
                try:
                    cid = json.loads(r["meta"] or "{}").get("card_id")
                except ValueError:
                    cid = None
                if cid is not None:
                    cards.append(cid)
        token = uuid.uuid4().hex[:8]
        self._stash[token] = {"rows": rows, "turns": removed, "chat_id": rows[0]["chat_id"] if rows else cur}
        loop = asyncio.get_running_loop()
        loop.call_later(UNDO_S, self._stash.pop, token, None)
        await self.hub.emit("chat.deleted", {"ids": ids, "turns": list(live.values()), "cards": cards, "token": token})
        return {"ok": True, "token": token, "ids": ids, "count": len(ids)}

    async def undo(self, token: str) -> dict:
        """Bring back what `delete_messages` removed, while its token lasts."""
        stash = self._stash.pop(str(token), None)
        if stash is None:
            return {"ok": False, "error": "Too late to undo that."}

        def work():
            if stash["chat_id"] is not None and not db.query_sync("SELECT id FROM chats WHERE id=?", (stash["chat_id"],)):
                return None
            for r in stash["rows"]:
                db.execute_sync("INSERT OR IGNORE INTO chat_log(id, turn_id, role, text, meta, ts, conv, chat_id) "
                                "VALUES(?,?,?,?,?,?,?,?)",
                                (r["id"], r["turn_id"], r["role"], r["text"], r["meta"], r["ts"], r["conv"], r["chat_id"]))
            cur = current_id()
            return stash["chat_id"] in (None, cur)
        in_current = await asyncio.to_thread(work)
        if in_current is None:
            return {"ok": False, "error": "That chat is gone."}
        if in_current and stash["turns"]:
            merged = sorted([*self.agent.turns, *stash["turns"]], key=lambda t: getattr(t, "seq", 0))
            self.agent.turns[:] = merged[-self.keep():]
        ids = [int(r["id"]) for r in stash["rows"]]
        await self.hub.emit("chat.restored", {"ids": ids, "token": str(token)})
        return {"ok": True, "ids": ids}

    # ------------------------------------------------------------------ commands
    def register(self) -> None:
        hub = self.hub

        @hub.command("chat.new")
        async def _new(data, client):
            return await self.new_chat()

        @hub.command("chat.continue")
        async def _continue(data, client):
            try:
                return await self.continue_chat(int(data.get("chat_id")))
            except (TypeError, ValueError):
                return {"ok": False, "error": "Which chat?"}

        @hub.command("chat.delete")
        async def _delete(data, client):
            return await self.delete_messages(data or {})

        @hub.command("chat.undo")
        async def _undo(data, client):
            return await self.undo(str((data or {}).get("token") or ""))

        @hub.command("chats.list")
        async def _list(data, client):
            return await self.listing()

        @hub.command("chats.delete")
        async def _delete_chat(data, client):
            try:
                return await self.delete_chat((data or {}).get("chat_id", "current"))
            except (TypeError, ValueError):
                return {"ok": False, "error": "Which chat?"}
