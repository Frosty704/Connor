"""Long-term memories, notes and todos (SQLite).

Also exposes:
* `memory_prompt_snippet(limit)` - bullet list of remembered facts for the system prompt.
* hub commands `memory.list` {kind?} -> {items} and `memory.delete` {id, kind?} -> {ok}, and `memory.undo`
  {id} -> {ok, restored} (takes back a fact Connor saved on its own; the background review is agent/memory_review.py).
"""
from __future__ import annotations

import logging
import re
import time
from datetime import datetime

from ...db import db
from ...hub import hub
from ..base import ToolContext, ToolResult, tool

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS info_memories(
    id INTEGER PRIMARY KEY, fact TEXT NOT NULL, category TEXT, ts REAL NOT NULL, source TEXT);
CREATE TABLE IF NOT EXISTS info_notes(
    id INTEGER PRIMARY KEY, title TEXT, text TEXT NOT NULL, ts REAL NOT NULL);
CREATE TABLE IF NOT EXISTS info_todos(
    id INTEGER PRIMARY KEY, text TEXT NOT NULL, due TEXT, done INTEGER NOT NULL DEFAULT 0,
    ts REAL NOT NULL, done_ts REAL);
"""
KINDS = {"memory": "info_memories", "note": "info_notes", "todo": "info_todos"}
_schema_for = None


def ensure_schema() -> None:
    global _schema_for
    if _schema_for != db.path:
        db.ensure_schema(SCHEMA)
        # Facts saved before Connor kept track of who saved them have no source (the tab says "saved earlier").
        if "source" not in {r["name"] for r in db.query_sync("PRAGMA table_info(info_memories)")}:
            db.execute_sync("ALTER TABLE info_memories ADD COLUMN source TEXT")
        _schema_for = db.path


# The schema is made at first use (_q / _x), not on import: importing this module (a test collecting it) must not
# write to whatever database the default path points at, and the column check above is a write.


async def _q(sql, args=()):
    ensure_schema()
    return await db.query(sql, args)


async def _x(sql, args=()):
    ensure_schema()
    return await db.execute(sql, args)


_STOP = {"the", "a", "an", "my", "i", "is", "are", "to", "of", "and", "or", "what", "do", "does", "about",
         "me", "you", "for", "in", "on", "it", "that", "this", "with", "remember", "know"}


def _words(q: str) -> list[str]:
    return [w for w in re.findall(r"[\w']+", (q or "").lower()) if w not in _STOP and len(w) > 1]


def _scored(rows: list[dict], field: str, query: str) -> list[tuple[int, dict]]:
    words = _words(query)
    if not words:
        return [(0, r) for r in rows]
    scored = []
    for r in rows:
        text = (str(r.get(field) or "") + " " + str(r.get("category") or r.get("title") or "")).lower()
        score = sum(1 for w in words if w in text) + (2 if query.strip().lower() in text else 0)
        if score:
            scored.append((score, r))
    scored.sort(key=lambda t: (-t[0], -t[1]["ts"]))
    return scored


def _rank(rows: list[dict], field: str, query: str) -> list[dict]:
    return [r for _, r in _scored(rows, field, query)]


def _date(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%b %d")


# =========================================================================== memories
MAX_FACT = 300                 # characters; a fact is one sentence, and every one is sent with every request
SOURCES = ("asked", "auto", "review")   # you asked / Connor saved it in the turn / the background review saved it

# What a secret looks like: a key, a token, a private key block, a card number, or "the password is ...".
# Memory goes into every request, so these are never kept. Deliberately about the shape, not the word:
# "dislikes changing passwords" is a preference and passes.
_SECRET_RES = [re.compile(p, re.I) for p in (
    r"-----BEGIN [A-Z ]*PRIVATE KEY",
    r"\b(?:sk|pk|rk|xox[abp]|ghp|gho|ghu|ghs|github_pat|AKIA|AIza|ya29|glpat|hf|eyJ)[-_A-Za-z0-9]{16,}",
    r"\bbearer\s+[A-Za-z0-9._~+/=-]{16,}",
    r"\b(?:\d[ -]?){13,19}\b",
    r"\b(?:password|passcode|passphrase|pin|api[ _-]?key|secret key|client secret|api secret|token|recovery code|backup code|"
    r"seed phrase|2fa code|otp|cvv|cvc)s?\b[^.\n]{0,20}?(?:\bis\b|\bare\b|:|=)\s*[\"'`]?\S{3,}",
    r"(?<![A-Za-z0-9])(?=[A-Za-z0-9_-]*\d)(?=[A-Za-z0-9_-]*[A-Za-z])[A-Za-z0-9_-]{28,}(?![A-Za-z0-9])",
)]


def looks_secret(text: str) -> bool:
    """True for text shaped like a password, key, token or card number. Used on what the background review
    reads and on every fact either way of saving would keep."""
    t = text or ""
    return any(r.search(t) for r in _SECRET_RES)


_NEAR_STOP = _STOP | {"user", "users", "owner", "owners", "s", "his", "her", "their", "he", "she", "they", "be", "was",
                      "has", "have", "had", "named", "called", "also", "really", "very"}


def _tokens(text: str) -> set[str]:
    return {w for w in re.findall(r"[\w]+", (text or "").lower().replace("'", "")) if w not in _NEAR_STOP and len(w) > 1}


def near_duplicate(a: str, b: str) -> bool:
    """The same fact worded again: equal ignoring case and punctuation, or nearly the same words (one holds
    the other, or three quarters of all words are shared). A new fact about the same thing has words of its own."""
    if (a or "").strip().lower() == (b or "").strip().lower():
        return True
    ta, tb = _tokens(a), _tokens(b)
    if not ta or not tb:
        return False
    common = len(ta & tb)
    if min(len(ta), len(tb)) >= 3 and common / min(len(ta), len(tb)) >= 0.9:
        return True
    return common / len(ta | tb) >= 0.75


async def find_duplicate(fact: str, rows: list[dict] | None = None) -> dict | None:
    for r in (rows if rows is not None else await _q("SELECT * FROM info_memories ORDER BY ts DESC")):
        if near_duplicate(fact, r["fact"]):
            return r
    return None


def clean_fact(fact: str) -> str:
    return re.sub(r"\s+", " ", (fact or "").strip())[:MAX_FACT].strip()


def _clean_category(category: str | None) -> str | None:
    return (category or "").strip().lower()[:30] or None


# What was last changed by Connor on its own, so Undo (memory.undo) can put it back: id -> the row as it was
# (None: it was added, so undoing deletes it). Held in memory only, a few at a time.
_undo: dict[int, dict | None] = {}
_UNDO_KEEP = 50


def _keep_undo(mid: int, before: dict | None) -> None:
    _undo[mid] = before
    while len(_undo) > _UNDO_KEEP:
        _undo.pop(next(iter(_undo)))


async def add_fact(fact: str, category: str | None, source: str) -> int:
    mid = await _x("INSERT INTO info_memories(fact, category, ts, source) VALUES(?,?,?,?)",
                   (fact, _clean_category(category), time.time(), source))
    _keep_undo(mid, None)
    return mid


async def update_fact(mid: int, fact: str, category: str | None, source: str) -> dict | None:
    """Change a fact in place. -> the row as it was, or None when there is no such id."""
    rows = await _q("SELECT * FROM info_memories WHERE id=?", (int(mid),))
    if not rows:
        return None
    before = rows[0]
    await _x("UPDATE info_memories SET fact=?, category=?, ts=?, source=? WHERE id=?",
             (fact, _clean_category(category) or before.get("category"), time.time(), source, int(mid)))
    _keep_undo(int(mid), before)
    return before


async def saved_event(hub, mid: int, fact: str, category: str | None, source: str, previous: str | None) -> None:
    """Tells the screens Connor kept something on its own: they show 'Remembered: ...' with Undo."""
    try:
        await hub.emit("memory.saved", {"id": mid, "fact": fact, "category": _clean_category(category),
                                         "source": source, "updated": previous is not None, "previous": previous})
    except Exception:
        log.exception("memory.saved event failed")


@tool(
    name="remember",
    description=(
        "Save a durable fact to long-term memory, without being asked (only if saving on its own is on, see the "
        "Memory rule), whenever something comes up that will matter in later conversations: the user's preferences "
        "and dislikes, people and pets in their life and how they relate to them, ongoing projects and where they "
        "stand, routines and plans with dates, and corrections they give you ('don't do X'). Not one-off requests, "
        "passing moods or states, anything shaped like a password, key or token, or what other people said in "
        "private. Most turns have nothing worth saving: then don't call this. Write ONE standalone third-person "
        "sentence ('The user's dog is named Biscuit', 'The user prefers metric units for cooking'). If a remembered fact already covers it "
        "or is out of date, pass its id as `replaces` to change it instead of adding another. Set asked=true only "
        "when the user told you to remember it. Remembered facts are in your context in future conversations. "
        "Returns the memory id."
    ),
    params={
        "type": "object",
        "properties": {
            "fact": {"type": "string", "description": "One standalone third-person sentence"},
            "category": {"type": "string", "description": "Optional: person, preference, place, device, schedule, other"},
            "replaces": {"type": "integer", "description": "Id of a remembered fact this one updates or corrects"},
            "asked": {"type": "boolean", "description": "true only if the user asked you to remember it",
                      "default": False},
        },
        "required": ["fact"],
    },
    category="memory",
)
async def remember(ctx: ToolContext, fact: str, category: str = "", replaces: int | None = None,
                   asked: bool = False) -> ToolResult:
    fact = clean_fact(fact)
    if not fact:
        return ToolResult.error("fact is empty")
    if looks_secret(fact):
        return ToolResult.error("That looks like a password, key or token, so it is not kept: remembered facts go into "
                                "every request. Tell the user it was not saved.")
    core_ = getattr(ctx, "core", None)
    if not asked and not getattr(getattr(getattr(getattr(core_, "settings", None), "s", None), "general", None),
                                 "remember_on_its_own", True):
        return ToolResult.error("Saving on its own is off: save only what the user asks for (asked=true).")
    source = "asked" if asked else "auto"
    hub_ = getattr(core_, "hub", None)
    if replaces is not None:
        before = await update_fact(int(replaces), fact, category, source)
        if before is None:
            return ToolResult.error(f"No memory #{replaces}.")
        if hub_ is not None and not asked:
            await saved_event(hub_, int(replaces), fact, category or before.get("category"), source, before["fact"])
        return ToolResult.text(f"Updated (#{int(replaces)}).")
    dup = await find_duplicate(fact)
    if dup:
        same = dup["fact"].strip().lower() == fact.lower()
        return ToolResult.text(f"Already remembered (#{dup['id']})." if same else
                               f"Already remembered (#{dup['id']}: {dup['fact']}). Nothing added; if the new wording is "
                               f"better, call remember again with replaces={dup['id']}.")
    mid = await add_fact(fact, category, source)
    if hub_ is not None and not asked:
        await saved_event(hub_, mid, fact, category, source, None)
    return ToolResult.text(f"Remembered (#{mid}).")


@tool(
    name="recall",
    description=(
        "Search long-term memory for facts about the user. With `query`, returns the best keyword matches; "
        "without, the most recent memories. Returns '#id fact (category)' lines and shows a list card."
    ),
    params={
        "type": "object",
        "properties": {"query": {"type": "string"}, "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20}},
        "required": [],
    },
    category="memory",
)
async def recall(ctx: ToolContext, query: str = "", limit: int = 20) -> ToolResult:
    limit = max(1, min(int(limit or 20), 100))
    rows = await _q("SELECT * FROM info_memories ORDER BY ts DESC")
    if query and query.strip():
        rows = _rank(rows, "fact", query)
    rows = rows[:limit]
    if not rows:
        return ToolResult.text("No matching memories." if query else "Nothing remembered yet.")
    items = [f"#{r['id']} {r['fact']}" + (f" ({r['category']})" if r.get("category") else "") for r in rows]
    await ctx.card("list", {"title": "Memories" + (f": {query}" if query else ""), "items": items})
    return ToolResult.text("\n".join(items))


async def _delete_matching(table: str, field: str, label: str, id_: int | None, query: str,
                           delete_all: bool = False) -> ToolResult:
    if id_ is not None:
        n = await _x(f"DELETE FROM {table} WHERE id=?", (int(id_),))
        return ToolResult.text(f"Deleted {label} #{id_}.") if n else ToolResult.error(f"No {label} #{id_}.")
    if not (query or "").strip():
        return ToolResult.error("give an id or a query")
    if not _words(query):
        return ToolResult.error("query has no searchable words; give an id")
    scored = _scored(await _q(f"SELECT * FROM {table}"), field, query)
    if not scored:
        return ToolResult.error(f"No {label} matches '{query}'.")
    best = scored[0][1]
    ties = [r for s, r in scored if s == scored[0][0]]
    if len(ties) > 1 and not delete_all:
        listing = "; ".join(f"#{r['id']} {r[field][:60]}" for r in ties[:8])
        return ToolResult.error(f"Several {label}s match - specify the id (or all=true): {listing}")
    targets = ties if delete_all else [best]
    for r in targets:
        await _x(f"DELETE FROM {table} WHERE id=?", (r["id"],))
    return ToolResult.text("Deleted " + "; ".join(f"{label} #{r['id']} '{r[field][:60]}'" for r in targets) + ".")


@tool(
    name="forget",
    description=(
        "Delete a long-term memory by `id`, or by `query` (deletes the single best match; if several match "
        "equally, lists them so you can pick an id; all=true deletes all of those). Returns what was deleted."
    ),
    params={
        "type": "object",
        "properties": {"id": {"type": "integer"}, "query": {"type": "string"}, "all": {"type": "boolean", "default": False}},
        "required": [],
    },
    category="memory",
)
async def forget(ctx: ToolContext, id: int | None = None, query: str = "", all: bool = False) -> ToolResult:  # noqa: A002
    return await _delete_matching("info_memories", "fact", "memory", id, query, all)


async def memory_prompt_snippet(limit: int = 40) -> str:
    """Compact bullet list of remembered facts (newest first) for the system prompt; '' if none. Each line
    starts with its id ('- #3 ...'), so `remember(replaces=3)` can change it without a recall first."""
    try:
        rows = await _q("SELECT id, fact, category FROM info_memories ORDER BY ts DESC LIMIT ?", (int(limit),))
    except Exception:
        log.exception("memory_prompt_snippet failed")
        return ""
    return "\n".join(f"- #{r['id']} {r['fact']}" + (f" [{r['category']}]" if r.get("category") else "") for r in rows)


# =========================================================================== notes
@tool(
    name="add_note",
    description="Save a note (free text the user wants to keep: ideas, codes, a parking spot, a quote). Returns the note id.",
    params={
        "type": "object",
        "properties": {"text": {"type": "string"}, "title": {"type": "string", "description": "Optional short title"}},
        "required": ["text"],
    },
    category="memory",
)
async def add_note(ctx: ToolContext, text: str, title: str = "") -> ToolResult:
    text = (text or "").strip()
    if not text:
        return ToolResult.error("text is empty")
    nid = await _x("INSERT INTO info_notes(title, text, ts) VALUES(?,?,?)", ((title or "").strip() or None, text, time.time()))
    return ToolResult.text(f"Note saved (#{nid}).")


@tool(
    name="list_notes",
    description="List saved notes, newest first, optionally filtered by a keyword `query`. Returns '#id date title: text' lines and shows a list card.",
    params={
        "type": "object",
        "properties": {"query": {"type": "string"}, "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20}},
        "required": [],
    },
    category="memory",
)
async def list_notes(ctx: ToolContext, query: str = "", limit: int = 20) -> ToolResult:
    limit = max(1, min(int(limit or 20), 100))
    rows = await _q("SELECT * FROM info_notes ORDER BY ts DESC")
    if query and query.strip():
        rows = _rank(rows, "text", query)
    rows = rows[:limit]
    if not rows:
        return ToolResult.text("No matching notes." if query else "No notes yet.")
    items = [f"#{r['id']} {_date(r['ts'])} " + (f"{r['title']}: " if r.get("title") else "") + r["text"] for r in rows]
    await ctx.card("list", {"title": "Notes" + (f": {query}" if query else ""), "items": items})
    return ToolResult.text("\n".join(i if len(i) < 400 else i[:400] + "…" for i in items))


@tool(
    name="delete_note",
    description="Delete a note by `id`, or by `query` (best match; ambiguous matches are listed so you can choose).",
    params={
        "type": "object",
        "properties": {"id": {"type": "integer"}, "query": {"type": "string"}},
        "required": [],
    },
    category="memory",
)
async def delete_note(ctx: ToolContext, id: int | None = None, query: str = "") -> ToolResult:  # noqa: A002
    return await _delete_matching("info_notes", "text", "note", id, query)


# =========================================================================== todos
@tool(
    name="add_todo",
    description=(
        "Add an item to the user's to-do list (optional free-text `due`, e.g. 'Friday'). For a timed alert use "
        "set_reminder instead/as well. Returns the todo id."
    ),
    params={
        "type": "object",
        "properties": {"text": {"type": "string"}, "due": {"type": "string"}},
        "required": ["text"],
    },
    category="memory",
)
async def add_todo(ctx: ToolContext, text: str, due: str = "") -> ToolResult:
    text = (text or "").strip()
    if not text:
        return ToolResult.error("text is empty")
    tid = await _x("INSERT INTO info_todos(text, due, ts) VALUES(?,?,?)", (text, (due or "").strip() or None, time.time()))
    return ToolResult.text(f"Added to-do #{tid}.")


@tool(
    name="list_todos",
    description="Show the to-do list (open items; include_done=true also shows completed ones). Returns '#id [ ] text (due)' lines and shows a list card.",
    params={
        "type": "object",
        "properties": {"include_done": {"type": "boolean", "default": False}},
        "required": [],
    },
    category="memory",
)
async def list_todos(ctx: ToolContext, include_done: bool = False) -> ToolResult:
    sql = "SELECT * FROM info_todos" + ("" if include_done else " WHERE done=0") + " ORDER BY done, ts"
    rows = await _q(sql)
    if not rows:
        return ToolResult.text("The to-do list is empty.")
    items = [f"#{r['id']} [{'x' if r['done'] else ' '}] {r['text']}" + (f" (due {r['due']})" if r.get("due") else "")
             for r in rows]
    await ctx.card("list", {"title": "To-do", "items": items})
    return ToolResult.text("\n".join(items))


@tool(
    name="complete_todo",
    description="Mark a to-do item done by `id` or by `query` text match (remove=true deletes it instead). Returns what changed.",
    params={
        "type": "object",
        "properties": {"id": {"type": "integer"}, "query": {"type": "string"}, "remove": {"type": "boolean", "default": False}},
        "required": [],
    },
    category="memory",
)
async def complete_todo(ctx: ToolContext, id: int | None = None, query: str = "", remove: bool = False) -> ToolResult:  # noqa: A002
    if remove:
        return await _delete_matching("info_todos", "text", "to-do", id, query)
    if id is None:
        if not (query or "").strip():
            return ToolResult.error("give an id or a query")
        rows = _rank(await _q("SELECT * FROM info_todos WHERE done=0"), "text", query)
        if not rows:
            return ToolResult.error(f"No open to-do matches '{query}'.")
        id = rows[0]["id"]
    rows = await _q("SELECT * FROM info_todos WHERE id=?", (int(id),))
    if not rows:
        return ToolResult.error(f"No to-do #{id}.")
    await _x("UPDATE info_todos SET done=1, done_ts=? WHERE id=?", (time.time(), int(id)))
    left = (await _q("SELECT COUNT(*) AS n FROM info_todos WHERE done=0"))[0]["n"]
    return ToolResult.text(f"Done: #{id} '{rows[0]['text']}'. {left} open item(s) left.")


# =========================================================================== hub commands
async def list_items(kind: str | None = None) -> list[dict]:
    out = []
    kinds = [kind] if kind in KINDS else list(KINDS)
    for k in kinds:
        for r in await _q(f"SELECT * FROM {KINDS[k]} ORDER BY ts DESC"):
            text = r.get("fact") or r.get("text") or ""
            item = {"id": r["id"], "kind": k, "text": text, "ts": r["ts"]}
            if k == "memory":
                item["category"] = r.get("category")
                item["source"] = r.get("source")           # asked / auto / review; None: saved before this was kept
            elif k == "note":
                item["title"] = r.get("title")
            else:
                item.update(done=bool(r["done"]), due=r.get("due"))
            out.append(item)
    return out


@hub.command("memory.list")
async def _cmd_list(data: dict, client=None):
    return {"items": await list_items((data or {}).get("kind"))}


@hub.command("memory.delete")
async def _cmd_delete(data: dict, client=None):
    data = data or {}
    kind = data.get("kind") or "memory"
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {list(KINDS)}")
    n = await _x(f"DELETE FROM {KINDS[kind]} WHERE id=?", (int(data["id"]),))
    if kind == "memory":
        _undo.pop(int(data["id"]), None)
    return {"ok": bool(n)}


@hub.command("memory.undo")
async def _cmd_undo(data: dict, client=None):
    """Take back what Connor saved on its own (the toast's Undo): an added fact is deleted, a changed one goes
    back to its old words. -> {ok, restored}. Only what Connor itself last changed can be undone."""
    mid = int((data or {})["id"])
    if mid not in _undo:
        return {"ok": False, "error": "Too late to undo that.", "restored": False}
    before = _undo.pop(mid)
    if before is None:
        n = await _x("DELETE FROM info_memories WHERE id=?", (mid,))
        return {"ok": bool(n), "restored": False}
    n = await _x("UPDATE info_memories SET fact=?, category=?, ts=?, source=? WHERE id=?",
                 (before["fact"], before.get("category"), before["ts"], before.get("source"), mid))
    return {"ok": bool(n), "restored": bool(n)}
