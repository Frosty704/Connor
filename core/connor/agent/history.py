"""Persistent chat history: every card / tool line / error is stored next to the user and
assistant text in `chat_log`, tagged with the conversation it belongs to, so the chat
(and its rich cards) survives a restart.

Conversations
  "general"          the user's own turns with Connor (agent turns, their cards & tools)
  "<prefix>:<name>"  a conversation provided by a module's history source (e.g. one Discord
                     DM: "discord:<friend>"); its items come from the source, not from
                     chat_log (cards routed there are stored but not replayed)
  "all"              everything, chronological, except sources with `in_all = False`
                     (Discord DMs, which show in the Discord sub-tab only)

A general row also belongs to one *chat* (`chat_id`, agent/chats.py): the current one, or an archived one
that can be read with `chat_id`. "general" and "all" show the current chat only.

Modules plug in through two registries (never hard-coded here):
* card kinds (connor/cards.py): `conversation(data)` routes a card to a conversation, and
  `replay=False` keeps a kind out of the chat-log replay;
* history sources (`register_source(prefix, source)`): an object with
      prefix: str
      in_all: bool = True                        # optional: False keeps it out of "all"
      async items(name: str | None, limit: int, before: float | None, earlier: bool = False)
          -> (items oldest first, has_more)      # name=None: items for the "all" view
      async conversations() -> list[{id, label, kind, ...}]

File URLs from `core.file_url()` embed the session's port and token; they are stored
as `connor-file:/<rel>` and rebuilt with the current port/token when history is read
(old sessions' raw URLs are rewritten too).
"""
from __future__ import annotations

import json
import logging
import re
import time
from typing import Any

from .. import cards
from ..db import db
from . import chats

log = logging.getLogger(__name__)

FILE_URL_RE = re.compile(r"http://127\.0\.0\.1:\d+/files/([^?\s\"'#]+)\?token=[^&\s\"'#]+")
STABLE_RE = re.compile(r"connor-file:/([^\s\"'#?]+)")
TOOL_FINAL = ("done", "error")
MAX_LIMIT = 500

_sources: dict[str, Any] = {}


def register_source(prefix: str, source: Any) -> None:
    """Add a history source for conversations "<prefix>:<name>" (see module docstring)."""
    _sources[str(prefix)] = source


def unregister_source(prefix: str) -> None:
    _sources.pop(str(prefix), None)


def sources() -> dict[str, Any]:
    return dict(_sources)


def migrate() -> None:
    cols = {r["name"] for r in db.query_sync("PRAGMA table_info(chat_log)")}
    if "conv" not in cols:
        db.execute_sync("ALTER TABLE chat_log ADD COLUMN conv TEXT DEFAULT 'general'")
    db.ensure_schema("CREATE INDEX IF NOT EXISTS chat_log_conv ON chat_log(conv, ts);")
    chats.ensure()                      # which chat each general row belongs to (agent/chats.py)


# --------------------------------------------------------------------------- URLs
def _walk(obj: Any, fn) -> Any:
    if isinstance(obj, str):
        return fn(obj)
    if isinstance(obj, list):
        return [_walk(x, fn) for x in obj]
    if isinstance(obj, dict):
        return {k: _walk(v, fn) for k, v in obj.items()}
    return obj


def stabilize(obj: Any) -> Any:
    """Replace session-bound file URLs with `connor-file:/<rel>`."""
    return _walk(obj, lambda s: FILE_URL_RE.sub(lambda m: f"connor-file:/{m.group(1)}", s) if "/files/" in s else s)


def resolve(obj: Any, core) -> Any:
    """Rebuild file URLs for the current session (stable form and stale raw URLs)."""
    port, token = getattr(core, "port", 0), getattr(core, "token", "")

    def fix(s: str) -> str:
        if "connor-file:/" in s:
            s = STABLE_RE.sub(lambda m: f"http://127.0.0.1:{port}/files/{m.group(1)}?token={token}", s)
        if "/files/" in s and "127.0.0.1" in s:
            s = FILE_URL_RE.sub(lambda m: f"http://127.0.0.1:{port}/files/{m.group(1)}?token={token}", s)
        return s
    return _walk(obj, fix)


# --------------------------------------------------------------------------- recording
def card_conversation(kind: str, data: dict) -> str:
    return cards.conversation_for(kind, data)


async def log_row(turn_id: str | None, role: str, text: str, meta: dict, conv: str = "general",
                  ts: float | None = None) -> int | None:
    """Store one row; a general row joins the current chat. -> its id (None if the write failed)."""
    try:
        args = (turn_id, role, text, json.dumps(stabilize(meta), default=str, ensure_ascii=False),
                ts or time.time(), conv)
        if conv != "general":
            return await db.execute("INSERT INTO chat_log(turn_id, role, text, meta, ts, conv) VALUES(?,?,?,?,?,?)", args)
        chats.ensure()
        return await db.execute("INSERT INTO chat_log(turn_id, role, text, meta, ts, conv, chat_id) VALUES(?,?,?,?,?,?,"
                                "(SELECT id FROM chats WHERE archived IS NULL ORDER BY id DESC LIMIT 1))", args)
    except Exception:
        log.exception("chat log write failed")
        return None


async def record_event(type: str, data: dict) -> None:
    """Hub listener: persist cards, finished tool lines and errors."""
    if type == "card":
        kind = str(data.get("kind") or "")
        d = data.get("data") or {}
        await log_row(data.get("turn_id"), "card", kind,
                      {"card_id": data.get("card_id"), "kind": kind, "data": d}, card_conversation(kind, d))
    elif type == "chat.tool" and data.get("status") in TOOL_FINAL:
        def _short_input(v):
            """The tool's arguments, kept short (for later 'why did that fail' checks)."""
            if not isinstance(v, dict):
                return None
            s = json.dumps(v, ensure_ascii=False, default=str)
            return v if len(s) <= 800 else {"_truncated": s[:800]}
        meta = {"tool_id": data.get("tool_id"), "status": data.get("status"),
                "summary": str(data.get("summary") or "")[:600], "ms": data.get("ms"),
                "input": _short_input(data.get("input"))}
        if isinstance(data.get("search"), dict):       # a tool search's timings and results (agent/toolsearch.py)
            meta["search"] = data["search"]
        await log_row(data.get("turn_id"), "tool", str(data.get("name") or ""), meta)
    elif type == "chat.error":
        await log_row(data.get("turn_id"), "error", str(data.get("error") or ""), {"detail": data.get("detail", "")})


async def recent_cards(core, limit: int = 40) -> list[dict]:
    """The newest cards of the chat log, newest first: [{ref, card_id, kind, data, ts}]. `ref` is
    the chat_log row id, so it stays valid after a restart (card ids don't). File URLs are
    rebuilt for this session. Kinds kept out of the replay (e.g. Discord drafts) are skipped."""
    rows = await db.query("SELECT id, meta, ts FROM chat_log WHERE role='card' ORDER BY id DESC LIMIT ?",
                          (int(limit),))
    out = []
    for r in rows:
        try:
            meta = json.loads(r["meta"] or "{}")
        except ValueError:
            continue
        kind = str(meta.get("kind") or "")
        if kind and cards.replayed(kind):
            out.append({"ref": str(r["id"]), "card_id": meta.get("card_id"), "kind": kind,
                        "data": resolve(meta.get("data") or {}, core), "ts": r["ts"]})
    return out


async def update_card_data(kind: str, key: str, value: Any, data: dict, scan: int = 200) -> bool:
    """Replace the stored data of the most recent `kind` card whose data[key] == value (e.g. a
    live_translation card finalised with its transcript). Card ids restart every session, so
    cards that change later are matched by a stable key in their data. -> found."""
    try:
        rows = await db.query("SELECT id, meta FROM chat_log WHERE role='card' AND text=? "
                              "ORDER BY id DESC LIMIT ?", (kind, scan))
        for r in rows:
            try:
                meta = json.loads(r["meta"] or "{}")
            except ValueError:
                continue
            if str((meta.get("data") or {}).get(key)) == str(value):
                meta["data"] = stabilize(data)
                await db.execute("UPDATE chat_log SET meta=? WHERE id=?",
                                 (json.dumps(meta, default=str, ensure_ascii=False), r["id"]))
                return True
    except Exception:
        log.exception("card update failed")
    return False


# --------------------------------------------------------------------------- reading
def _row_item(r: dict, core, capture_url) -> dict | None:
    try:
        meta = json.loads(r["meta"] or "{}")
    except ValueError:
        meta = {}
    base = {"id": r.get("id"), "turn_id": r["turn_id"], "ts": r["ts"], "conversation": r.get("conv") or "general"}
    role = r["role"]
    if role == "user":
        imgs = [u for u in (capture_url(c) for c in meta.get("captures") or []) if u]
        return {**base, "type": "user", "text": r["text"], "source": meta.get("source", ""), "images": imgs}
    if role == "assistant":
        return {**base, "type": "assistant", "text": r["text"], "model": meta.get("model"),
                "usage": meta.get("usage"), "ms": meta.get("ms")}
    if role == "tool":
        return {**base, "type": "tool", "name": r["text"], "tool_id": meta.get("tool_id"),
                "status": meta.get("status"), "summary": meta.get("summary", ""), "ms": meta.get("ms")}
    if role == "card":
        return {**base, "type": "card", "card_id": meta.get("card_id"), "kind": meta.get("kind") or r["text"],
                "data": resolve(meta.get("data") or {}, core)}
    if role == "error":
        return {**base, "type": "error", "text": r["text"], "detail": meta.get("detail", "")}
    return None


def general_items(core, limit: int, before: float | None, chat_id: int | None = None) -> tuple[list[dict], bool]:
    """Newest `limit` general items before `before`, oldest first. Of the current chat, or of the
    archived one `chat_id` names."""
    from ..capture.store import store as capture_store

    def capture_url(cid: str) -> str | None:
        try:
            c = capture_store.get(cid)
            if c:
                return core.file_url(c.path)
            # a deleted capture keeps its URL (it answers 404): the chat shows "Image deleted" there
            return core.file_url(capture_store.root / f"{cid}.png") if capture_store.was_deleted(cid) else None
        except Exception:
            return None
    chats.ensure()
    cond, cargs = chats.chat_cond(chat_id)
    sql = (f"SELECT id, turn_id, role, text, meta, ts, conv FROM chat_log WHERE COALESCE(conv,'general')='general' AND {cond}"
           + (" AND ts < ?" if before else "") + " ORDER BY ts DESC, id DESC LIMIT ?")
    args: list = cargs + ([before] if before else []) + [limit + 1]
    rows = db.query_sync(sql, args)
    more = len(rows) > limit
    items = [it for it in (_row_item(r, core, capture_url) for r in reversed(rows[:limit]))
             if it and not (it["type"] == "card" and not cards.replayed(it["kind"]))]
    return items, more


def merge(sources: list[tuple[list[dict], bool]], limit: int) -> tuple[list[dict], bool]:
    items = sorted((it for src, _ in sources for it in src), key=lambda it: it["ts"])
    more = any(m for _, m in sources) or len(items) > limit
    return items[-limit:], more


async def history(core, conversation: str, limit: int = 100, before: float | None = None,
                  chat_id: int | None = None) -> dict:
    """chat_id: read an archived chat (conversation "general" only; the other conversations are not chats)."""
    import asyncio
    limit = max(1, min(MAX_LIMIT, int(limit or 100)))
    parts: list[tuple[list[dict], bool]] = []
    if chat_id is not None and conversation != "general":
        chat_id = None
    if conversation in ("all", "general"):
        parts.append(await asyncio.to_thread(general_items, core, limit, before, chat_id))
    for prefix, src in list(_sources.items()):
        try:
            if conversation == "all":
                if getattr(src, "in_all", True):
                    parts.append(await src.items(None, limit, before))
            elif conversation.startswith(prefix + ":"):
                parts.append(await src.items(conversation.split(":", 1)[1], limit, before, earlier=True))
        except Exception:
            log.exception("history source %s failed", prefix)
    items, more = merge(parts, limit) if parts else ([], False)
    return {"conversation": conversation, "items": items, "has_more": more,
            "next_before": items[0]["ts"] if items else None}


async def conversations(core) -> list[dict]:
    """Conversation tabs: general + those of the history sources (e.g. one per Discord friend,
    ordered by most recent activity)."""
    out = [{"id": "general", "label": "General", "kind": "general"}]
    for prefix, src in list(_sources.items()):
        try:
            out += await src.conversations()
        except Exception:
            log.exception("history source %s conversations failed", prefix)
    return out
