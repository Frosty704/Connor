"""Persona storage: SQLite tables + files under data/persona/.

Tables
  persona_messages  imported DM history (author 'me' = the account, 'them' = the friend). The account
                    includes what Connor sent in the owner's name: by_connor = 1 marks those lines. They
                    stay in the chat, but never teach the owner's style: conversations() and emoji_profile() skip them
  persona_drafts    replies waiting for the user's approval (status pending/sent/skipped)
  persona_log       everything the persona sent or decided (auto_sent, draft, aborted, ...)
  persona_meta      small key/value state (self user id, pause, last build)
  persona_group_messages   what was read in group DMs. A table of its own, on purpose: everything
                    that learns the owner's style or searches their DMs reads persona_messages,
                    so none of a group's messages can reach any of that
"""
from __future__ import annotations

import json
import re
from typing import Any, Callable, Iterable

from ....db import db
from ....personas import links
from ....personas.retrieve import norm_name
# the profile files moved to the core (Connor needs them with this module off); same names here
from ....personas.store import (friend_notes_path, friends_dir, is_user_edited, keep_additions,  # noqa: F401
                                persona_dir, read_text, safe_name, sha, stats_path, write_generated, write_user)
from ....personas.store import master_path as profile_path  # noqa: F401

SCHEMA = """
CREATE TABLE IF NOT EXISTS persona_messages(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    channel_id TEXT NOT NULL,
    friend TEXT NOT NULL,
    author TEXT NOT NULL CHECK(author IN ('me','them')),
    text TEXT NOT NULL,
    ts REAL NOT NULL,
    msg_id TEXT NOT NULL UNIQUE,
    source TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS persona_messages_ch ON persona_messages(channel_id, ts);
CREATE INDEX IF NOT EXISTS persona_messages_friend ON persona_messages(friend COLLATE NOCASE);
CREATE TABLE IF NOT EXISTS persona_drafts(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    friend TEXT NOT NULL,
    incoming TEXT,
    messages TEXT,
    reason TEXT,
    confidence REAL,
    escalate INTEGER DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending',
    note TEXT DEFAULT '',
    source TEXT DEFAULT '',
    created REAL,
    updated REAL
);
CREATE INDEX IF NOT EXISTS persona_drafts_status ON persona_drafts(status);
CREATE TABLE IF NOT EXISTS persona_log(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL,
    friend TEXT,
    action TEXT,
    incoming TEXT,
    messages TEXT,
    confidence REAL,
    reason TEXT,
    draft_id INTEGER
);
CREATE INDEX IF NOT EXISTS persona_log_ts ON persona_log(action, ts);
CREATE TABLE IF NOT EXISTS persona_meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS persona_group_messages(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    channel_id TEXT NOT NULL,
    msg_id TEXT NOT NULL UNIQUE,
    author TEXT NOT NULL CHECK(author IN ('me','them')),
    name TEXT DEFAULT '',
    text TEXT NOT NULL,
    ts REAL NOT NULL,
    via TEXT DEFAULT '',
    reply_to TEXT DEFAULT '',
    attachments TEXT
);
CREATE INDEX IF NOT EXISTS persona_group_ch ON persona_group_messages(channel_id, ts);
"""


def ensure_schema() -> None:
    db.ensure_schema(SCHEMA)
    cols = {r["name"] for r in db.query_sync("PRAGMA table_info(persona_messages)")}
    if "by_connor" not in cols:     # 1 = a line Connor sent in the owner's name; NULL = the owner's or unknown
        db.execute_sync("ALTER TABLE persona_messages ADD COLUMN by_connor INTEGER")
    cols = {r["name"] for r in db.query_sync("PRAGMA table_info(persona_log)")}
    if "meta" not in cols:          # incoming DMs keep their attachments here (Chat tab history)
        db.execute_sync("ALTER TABLE persona_log ADD COLUMN meta TEXT")
    cols = {r["name"] for r in db.query_sync("PRAGMA table_info(persona_drafts)")}
    for col in ("reply_to", "reply_preview"):       # the message a draft replies to, and its text
        if col not in cols:
            db.execute_sync(f"ALTER TABLE persona_drafts ADD COLUMN {col} TEXT DEFAULT ''")
    db.ensure_schema("CREATE INDEX IF NOT EXISTS persona_log_friend ON persona_log(friend COLLATE NOCASE, ts);")


# --------------------------------------------------------------------------- meta
def meta_get(key: str, default: Any = None) -> Any:
    rows = db.query_sync("SELECT value FROM persona_meta WHERE key=?", (key,))
    if not rows:
        return default
    try:
        return json.loads(rows[0]["value"])
    except ValueError:
        return default


def meta_set(key: str, value: Any) -> None:
    db.execute_sync("INSERT INTO persona_meta(key, value) VALUES(?,?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, json.dumps(value)))


# --------------------------------------------------------------------------- messages
def insert_messages(rows: Iterable[tuple], by_connor: Iterable[str] = ()) -> tuple[int, int]:
    """rows: (channel_id, friend, author, text, ts, msg_id, source). Idempotent upsert by
    msg_id: an existing row only has author/friend corrected (re-import with a fixed
    `me`). by_connor: msg_ids of these rows that Connor sent in the owner's name; they're
    marked in the same transaction, and a mark is never taken off. Returns (new, updated)."""
    rows = list(rows)
    if not rows:
        return 0, 0
    marked = [(str(i),) for i in dict.fromkeys(by_connor)]
    with db._lock:   # one transaction for speed
        conn = db.conn
        n0 = conn.execute("SELECT COUNT(*) FROM persona_messages").fetchone()[0]
        before = conn.total_changes
        conn.execute("BEGIN")
        try:
            conn.executemany(
                "INSERT INTO persona_messages(channel_id, friend, author, text, ts, msg_id, source) "
                "VALUES(?,?,?,?,?,?,?) ON CONFLICT(msg_id) DO UPDATE SET "
                "author=excluded.author, friend=excluded.friend "
                "WHERE persona_messages.author<>excluded.author OR persona_messages.friend<>excluded.friend",
                rows)
            changed = conn.total_changes - before
            if marked:
                conn.executemany("UPDATE persona_messages SET by_connor=1 WHERE msg_id=? AND author='me' "
                                 "AND by_connor IS NOT 1", marked)
                if conn.total_changes > before + changed:      # a line was newly marked: the emoji habits cached
                    conn.execute("DELETE FROM persona_meta WHERE key = ?", (EMOJI_CACHE_KEY,))    # may hold it
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        new = conn.execute("SELECT COUNT(*) FROM persona_messages").fetchone()[0] - n0
        return new, changed - new


def all_messages() -> list[dict]:
    """The owner's conversations for learning: what Connor sent in their name isn't in them."""
    return _read_clean(db.query_sync("SELECT channel_id, friend, author, text, ts, msg_id, source FROM persona_messages "
                                     "WHERE by_connor IS NOT 1 ORDER BY channel_id, ts, id"))


def _read_clean(rows: list[dict]) -> list[dict]:
    """Read time, for what is already stored (the corpus is never rewritten): a URL becomes its tag and a line of only
    tags becomes the attachment stand-in, so nothing that learns or retrieves from these rows meets a link."""
    for r in rows:
        t = r["text"]
        if t and links.has_url(t):
            r["text"] = links.store_text(t)
    return rows


def conversations(max_per_channel: int | None = None) -> dict[str, list[dict]]:
    """channel_id -> messages oldest first (optionally only the newest N per channel). Everything
    that learns the owner's style or retrieves their lines reads this, so it leaves out the lines
    Connor sent in their name: the owner's habits are measured from the owner's own words."""
    if max_per_channel:
        rows = db.query_sync(
            "SELECT channel_id, friend, author, text, ts, msg_id, source FROM ("
            " SELECT *, ROW_NUMBER() OVER (PARTITION BY channel_id ORDER BY ts DESC) rn FROM persona_messages"
            " WHERE by_connor IS NOT 1)"
            " WHERE rn <= ? ORDER BY channel_id, ts, id", (int(max_per_channel),))
        _read_clean(rows)
    else:
        rows = all_messages()
    out: dict[str, list[dict]] = {}
    for r in rows:
        out.setdefault(r["channel_id"], []).append(r)
    return out


def recent_for_friend(friend: str, limit: int = 60, before_ts: float | None = None) -> list[dict]:
    """Newest messages with a friend from the local history, oldest first. All of them, Connor's
    own included: this is the chat as it was, and `by_connor` says which lines Connor sent."""
    sql = ("SELECT author, friend, text, ts, msg_id, by_connor FROM persona_messages WHERE friend = ? COLLATE NOCASE"
           + (" AND ts < ?" if before_ts else "") + " ORDER BY ts DESC LIMIT ?")
    args = [friend] + ([before_ts] if before_ts else []) + [int(limit)]
    rows = db.query_sync(sql, args)
    return [{"author": r["author"], "name": r["friend"] if r["author"] == "them" else None, "text": r["text"],
             "ts": r["ts"], "id": r["msg_id"], "by_connor": bool(r["by_connor"])} for r in reversed(rows)]


def last_message_ts(friend: str) -> float:
    """Time of the newest stored message with a friend, 0 with none."""
    rows = db.query_sync("SELECT MAX(ts) last FROM persona_messages WHERE friend = ? COLLATE NOCASE", (friend,))
    return float(rows[0]["last"] or 0) if rows else 0.0


EMOJI_CACHE_KEY = "emoji_profile"       # persona_meta key of the cached emoji_profile(); dropped when lines get marked


def forget_emoji_profile() -> None:
    """Drop the cached emoji habits so the next emoji_profile() measures again (it would otherwise
    keep up to a day of habits learned from lines since marked as Connor's)."""
    db.execute_sync("DELETE FROM persona_meta WHERE key = ?", (EMOJI_CACHE_KEY,))


_EMOJI_UNI = re.compile("[\U0001F300-\U0001FAFF☀-➿]")
_EMOJI_CUSTOM = re.compile(r"<a?:(\w{2,32}):\d+>|(?<![\w<]):(\w{2,32}):(?!\d)")


def emoji_profile(max_messages: int = 60000, max_age_s: float = 86400) -> dict:
    """How often the user uses emoji, and which (cached for a day in persona_meta)."""
    import json as _json
    import time as _time
    from collections import Counter

    cached = meta_get(EMOJI_CACHE_KEY)
    if isinstance(cached, str):
        try:
            cached = _json.loads(cached)
        except ValueError:
            cached = None
    if isinstance(cached, dict) and _time.time() - cached.get("ts", 0) < max_age_s:
        return cached
    rows = db.query_sync("SELECT text FROM persona_messages WHERE author='me' AND by_connor IS NOT 1 "
                         "ORDER BY ts DESC LIMIT ?", (int(max_messages),))
    uni, custom, n_uni, n_custom = Counter(), Counter(), 0, 0
    for r in rows:
        t = r["text"]
        u = _EMOJI_UNI.findall(t)
        c = [a or b for a, b in _EMOJI_CUSTOM.findall(t)]
        uni.update(u)
        custom.update(c)
        n_uni += bool(u)
        n_custom += bool(c)
    n = len(rows)
    d = {"ts": _time.time(), "messages": n,
         "unicode_rate": round(n_uni / n, 4) if n else 0.0, "custom_rate": round(n_custom / n, 4) if n else 0.0,
         "top_unicode": [e for e, _ in uni.most_common(5)], "top_custom": [e for e, _ in custom.most_common(20)]}
    meta_set(EMOJI_CACHE_KEY, d)
    return d


def channel_for_friend(friend: str) -> str | None:
    rows = db.query_sync("SELECT channel_id, COUNT(*) n FROM persona_messages WHERE friend = ? COLLATE NOCASE "
                         "GROUP BY channel_id ORDER BY n DESC LIMIT 1", (friend,))
    return rows[0]["channel_id"] if rows else None


def remember_live(friend: str, msgs: list[dict]) -> int:
    """Store messages read live through the Discord bridge so history stays current. A message
    with `by_connor` true is one Connor sent in the owner's name: it's stored marked."""
    chan = channel_for_friend(friend) or f"bridge:{friend.lower()}"
    rows = [(chan, friend, m["author"], str(m.get("text") or "").strip(), float(m.get("ts") or 0), str(m["id"]),
             "bridge") for m in msgs
            if m.get("id") and m.get("author") in ("me", "them") and str(m.get("text") or "").strip()]
    marked = [str(m["id"]) for m in msgs if m.get("by_connor") and m.get("author") == "me" and m.get("id")]
    return insert_messages(rows, marked)[0] if rows else 0


def connor_marked(msg_ids: Iterable[str]) -> set[str]:
    """Which of these stored messages are marked as Connor's own lines."""
    ids = [str(i) for i in msg_ids if i]
    out: set[str] = set()
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        rows = db.query_sync(f"SELECT msg_id FROM persona_messages WHERE by_connor = 1 AND msg_id IN "
                             f"({','.join('?' * len(chunk))})", chunk)
        out |= {r["msg_id"] for r in rows}
    return out


SENT_ACTIONS = ("auto_sent", "draft_sent")      # persona_log rows for what went out in the owner's name
SENT_BEFORE_S, SENT_AFTER_S = 900, 300          # a stored line's time against its log row's (the log comes after)


def _sent_text(t: str) -> str:
    return re.sub(r"\s+", " ", str(t or "")).strip().lower()


def pair_sent(sent: Iterable[tuple[float, str]], rows: Iterable[tuple[Any, float, str]]) -> set:
    """Which stored lines are ones Connor sent. sent: (time, text) of what went out, text already
    without a DM's prefix; rows: (key, time, text) of stored lines of the owner's account in the
    same chat. A sent line explains one row: the same words (case and spacing ignored) closest in
    time, within SENT_BEFORE_S before to SENT_AFTER_S after the sent line's time. Returns the keys."""
    by_text: dict[str, list[tuple[Any, float]]] = {}
    for key, ts, text in rows:
        by_text.setdefault(_sent_text(text), []).append((key, float(ts or 0)))
    claimed: set = set()
    for ts, text in sorted(sent):
        best = None
        for key, rts in by_text.get(_sent_text(text), ()):
            d = rts - float(ts or 0)
            if key in claimed or not (-SENT_BEFORE_S <= d <= SENT_AFTER_S):
                continue
            rank = (abs(d), d > 0)          # as near as it gets; a tie goes to the line at or before the send
            if best is None or rank < best[0]:
                best = (rank, key)
        if best:
            claimed.add(best[1])
    return claimed


def _logged_lines(row: dict, unprefix: Callable[[str, str], str] | None) -> list[tuple[float, str]]:
    """(time, text) of each line of text in a persona_log row for something that went out. A GIF,
    image or card has no text to find in the chat, so it isn't one."""
    try:
        msgs = json.loads(row["messages"] or "[]")
    except ValueError:
        return []
    out = []
    for m in msgs if isinstance(msgs, list) else []:
        t = _sent_text(unprefix(row["friend"], str(m)) if unprefix else str(m))
        if t and not re.match(r"^\[(gif|image|card)\b", t):
            out.append((float(row["ts"] or 0), t))
    return out


def recent_sent(friend: str, since: float, unprefix: Callable[[str, str], str] | None = None
                ) -> list[tuple[float, str]]:
    """(time, text) of what Connor sent this friend since `since`, from persona_log."""
    rows = db.query_sync("SELECT friend, ts, messages FROM persona_log WHERE friend = ? COLLATE NOCASE "
                         "AND action IN (?, ?) AND ts >= ?", (friend, *SENT_ACTIONS, float(since)))
    return [x for r in rows for x in _logged_lines(r, unprefix)]


def mark_connor_sent(unprefix: Callable[[str, str], str] | None = None) -> int:
    """Mark the stored lines Connor sent in the owner's name, from what persona_log says it sent
    (auto_sent, draft_sent): same friend, same words (a DM's prefix removed with `unprefix(friend,
    text)`, case and spacing ignored), and a time within a few minutes of its log row. A sent line
    explains one stored line only, the closest in time, so an owner's own "ok" typed beside a sent
    "ok" isn't taken too. Only sets the mark: no text or author is changed, nothing is deleted or
    unmarked, and running it again marks nothing new. Returns how many it marked."""
    sent: dict[str, list[tuple[float, str]]] = {}
    for r in db.query_sync("SELECT friend, ts, messages FROM persona_log WHERE action IN (?, ?) "
                           "AND friend IS NOT NULL AND friend <> '' ORDER BY ts", SENT_ACTIONS):
        sent.setdefault(norm_name(r["friend"]), []).extend(_logged_lines(r, unprefix))
    sent = {k: v for k, v in sent.items() if v}
    if not sent:
        return 0
    first = min(ts for v in sent.values() for ts, _ in v) - SENT_BEFORE_S
    cand: dict[str, dict[str, list[tuple[float, int, bool]]]] = {}     # friend -> text -> [(ts, id, marked)]
    for r in db.query_sync("SELECT id, friend, text, ts, by_connor FROM persona_messages "
                           "WHERE author = 'me' AND ts >= ?", (first,)):
        k = norm_name(r["friend"])
        if k in sent:
            cand.setdefault(k, {}).setdefault(
                _sent_text(unprefix(r["friend"], r["text"] or "") if unprefix else r["text"]), []).append(
                (float(r["ts"] or 0), r["id"], r["by_connor"] == 1))
    take: list[int] = []
    for k, lines in sent.items():
        marked = {rid for rows in cand.get(k, {}).values() for _, rid, was in rows if was}
        pairs = pair_sent(lines, [(rid, rts, t) for t, rows in cand.get(k, {}).items() for rts, rid, _ in rows])
        take += [rid for rid in pairs if rid not in marked]
    for i in range(0, len(take), 500):
        chunk = take[i:i + 500]
        db.execute_sync(f"UPDATE persona_messages SET by_connor = 1 WHERE by_connor IS NOT 1 AND id IN "
                        f"({','.join('?' * len(chunk))})", chunk)
    if take:
        forget_emoji_profile()          # habits cached before this mark may have been learned from these lines
    return len(take)


def group_add(channel_id: str, m: dict, via: str = "") -> bool:
    """Store one message read in a group; True if it wasn't known yet. `via` says how a line of
    the owner's got there: auto (Connor), typed (the Discord sub-tab), "" (seen in the chat)."""
    with db._lock:
        if group_author(channel_id, m["id"]):
            return False
        db.execute_sync(
            "INSERT INTO persona_group_messages(channel_id, msg_id, author, name, text, ts, via, reply_to, "
            "attachments) VALUES(?,?,?,?,?,?,?,?,?)",
            (channel_id, str(m["id"]), "me" if m.get("author") == "me" else "them", str(m.get("name") or ""),
             str(m.get("text") or ""), float(m.get("ts") or 0), via, str(m.get("reply_to") or ""),
             json.dumps(m.get("attachments") or [], ensure_ascii=False)))
    return True


GROUP_VIA_CONNOR = ("auto", "draft")     # `via` of a group line Connor sent (not "typed" by the owner, not "")


def group_recent(channel_id: str, limit: int = 40, before_ts: float | None = None) -> list[dict]:
    """Newest messages of a group, oldest first. `by_connor`: a line Connor sent in the owner's name."""
    rows = db.query_sync(
        "SELECT msg_id, author, name, text, ts, via, reply_to, attachments FROM persona_group_messages "
        "WHERE channel_id=?" + (" AND ts < ?" if before_ts else "") + " ORDER BY ts DESC, id DESC LIMIT ?",
        [channel_id] + ([before_ts] if before_ts else []) + [int(limit)])
    return [{"id": r["msg_id"], "author": r["author"], "name": r["name"], "text": r["text"], "ts": r["ts"],
             "via": r["via"], "by_connor": r["author"] == "me" and r["via"] in GROUP_VIA_CONNOR,
             "reply_to": r["reply_to"], "attachments": json.loads(r["attachments"] or "[]")}
            for r in reversed(rows)]


def group_known(channel_id: str, ids: list[str]) -> set[str]:
    """Which of these message ids are already stored."""
    out: set[str] = set()
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        rows = db.query_sync(f"SELECT msg_id FROM persona_group_messages WHERE channel_id=? AND msg_id IN "
                             f"({','.join('?' * len(chunk))})", [channel_id, *chunk])
        out |= {r["msg_id"] for r in rows}
    return out


def group_last_ts(channel_id: str) -> float:
    rows = db.query_sync("SELECT MAX(ts) last FROM persona_group_messages WHERE channel_id=?", (channel_id,))
    return float(rows[0]["last"] or 0) if rows else 0.0


def group_author(channel_id: str, msg_id: str) -> str:
    """'me' or 'them' for a stored message of this group, "" when it isn't stored."""
    rows = db.query_sync("SELECT author FROM persona_group_messages WHERE channel_id=? AND msg_id=?",
                         (channel_id, str(msg_id)))
    return rows[0]["author"] if rows else ""


def counts() -> dict:
    rows = db.query_sync("SELECT friend, author, COUNT(*) n, MIN(ts) first, MAX(ts) last FROM persona_messages "
                         "GROUP BY friend COLLATE NOCASE, author")
    out: dict[str, dict] = {}
    for r in rows:
        f = out.setdefault(r["friend"], {"me": 0, "them": 0, "first": r["first"], "last": r["last"]})
        f[r["author"]] = r["n"]
        f["first"] = min(f["first"], r["first"])
        f["last"] = max(f["last"], r["last"])
    return out


def channel_friend(channel_id: str) -> str | None:
    rows = db.query_sync("SELECT friend FROM persona_messages WHERE channel_id=? LIMIT 1", (channel_id,))
    return rows[0]["friend"] if rows else None


def existing_ids(ids: list[str], author: str | None = None) -> int:
    if not ids:
        return 0
    n = 0
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        q = f"SELECT COUNT(*) n FROM persona_messages WHERE msg_id IN ({','.join('?' * len(chunk))})"
        args: list = list(chunk)
        if author:
            q += " AND author=?"
            args.append(author)
        n += db.query_sync(q, args)[0]["n"]
    return n
