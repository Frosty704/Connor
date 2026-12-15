"""Full-text search over imported Discord DM history (persona_messages).

An SQLite FTS5 index (external content = persona_messages) is kept in sync by
triggers. The first build backfills existing rows in batches on a background
thread, releasing the DB lock between batches so the rest of Connor never stalls.

    search(query, friend=None, author=None, since=None, until=None, order="newest", limit=20, context=1)
    around(friend, when, count=40, direction="around")
    index_status()
"""
from __future__ import annotations

import datetime as dt
import logging
import re
import threading
import time

from ....db import db
from . import store

log = logging.getLogger(__name__)

FTS_SCHEMA = """
CREATE VIRTUAL TABLE IF NOT EXISTS persona_fts USING fts5(
    text, content='persona_messages', content_rowid='id', tokenize='unicode61 remove_diacritics 2');
CREATE TRIGGER IF NOT EXISTS persona_fts_ai AFTER INSERT ON persona_messages BEGIN
    INSERT INTO persona_fts(rowid, text) VALUES (new.id, new.text);
END;
CREATE TRIGGER IF NOT EXISTS persona_fts_ad AFTER DELETE ON persona_messages BEGIN
    INSERT INTO persona_fts(persona_fts, rowid, text) VALUES ('delete', old.id, old.text);
END;
CREATE TRIGGER IF NOT EXISTS persona_fts_au AFTER UPDATE OF text ON persona_messages BEGIN
    INSERT INTO persona_fts(persona_fts, rowid, text) VALUES ('delete', old.id, old.text);
    INSERT INTO persona_fts(rowid, text) VALUES (new.id, new.text);
END;
"""
BATCH = 50_000
MAX_TEXT = 300

_lock = threading.Lock()
_thread: threading.Thread | None = None
_progress = {"state": "unknown", "done": 0, "total": 0, "started": 0.0, "error": ""}


# --------------------------------------------------------------------------- index
def _meta_int(key: str) -> int | None:
    v = store.meta_get(key)
    try:
        return int(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def ensure_index(background: bool = True) -> dict:
    """Create the FTS table + triggers and backfill rows that predate them."""
    global _thread
    with _lock:
        store.ensure_schema()
        if _meta_int("fts_target") is None:
            # Triggers index every row inserted from now on; rows up to the current
            # max id are backfilled below. Same DB lock so no insert slips between.
            with db._lock:
                mx = db.query_sync("SELECT COALESCE(MAX(id), 0) AS m FROM persona_messages")[0]["m"]
                db.ensure_schema(FTS_SCHEMA)
                store.meta_set("fts_target", mx)
                store.meta_set("fts_upto", 0)
        else:
            db.ensure_schema(FTS_SCHEMA)
        target, upto = _meta_int("fts_target") or 0, _meta_int("fts_upto") or 0
        if upto >= target:
            _progress.update(state="ready", done=target, total=target)
            return index_status()
        if _thread and _thread.is_alive():
            return index_status()
        _progress.update(state="building", done=upto, total=target, started=time.time(), error="")
        if background:
            _thread = threading.Thread(target=_backfill, args=(upto, target), name="persona-fts", daemon=True)
            _thread.start()
        else:
            _backfill(upto, target)
    return index_status()


def _backfill(upto: int, target: int) -> None:
    t0 = time.perf_counter()
    try:
        while upto < target:
            hi = min(upto + BATCH, target)
            with db._lock:
                conn = db.conn
                conn.execute("BEGIN")
                try:
                    conn.execute("INSERT INTO persona_fts(rowid, text) SELECT id, text FROM persona_messages "
                                 "WHERE id > ? AND id <= ?", (upto, hi))
                    conn.execute("INSERT OR REPLACE INTO persona_meta(key, value) VALUES('fts_upto', ?)",
                                 (str(hi),))
                    conn.execute("COMMIT")
                except Exception:
                    conn.execute("ROLLBACK")
                    raise
            upto = hi
            _progress["done"] = upto
            time.sleep(0.01)          # let other DB users in between batches
        _progress["state"] = "ready"
        log.info("persona search index built: %d rows in %.1fs", target, time.perf_counter() - t0)
    except Exception as e:  # noqa: BLE001
        _progress.update(state="error", error=repr(e))
        log.exception("persona search index build failed")


def index_status() -> dict:
    p = dict(_progress)
    if p["total"]:
        p["pct"] = round(100 * p["done"] / p["total"], 1)
    return p


# --------------------------------------------------------------------------- helpers
def _fts_query(q: str) -> str:
    """Friendly query -> FTS5 syntax. Quoted phrases stay phrases; words are ANDed;
    a trailing * keeps prefix search; ' OR ' between terms is honored."""
    q = q.strip()
    if not q:
        raise ValueError("empty query")
    parts = []
    for chunk in re.split(r"\s+OR\s+", q):
        terms = []
        for m in re.finditer(r'"([^"]+)"|(\S+)', chunk):
            if m.group(1):
                words = re.findall(r"\w+", m.group(1))
                if words:
                    terms.append('"' + " ".join(words) + '"')
            else:
                raw = m.group(2)
                prefix = raw.endswith("*")
                words = re.findall(r"\w+", raw)
                for i, w in enumerate(words):
                    terms.append(f'"{w}"' + ("*" if prefix and i == len(words) - 1 else ""))
        if terms:
            parts.append("(" + " AND ".join(terms) + ")")
    if not parts:
        raise ValueError("query has no searchable words")
    return " OR ".join(parts)


def _ts(value) -> float | None:
    """Accepts unix seconds, 'YYYY', 'YYYY-MM', 'YYYY-MM-DD', or ISO datetime (local time)."""
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value).strip()
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M", "%Y-%m-%d", "%Y-%m", "%Y"):
        try:
            return dt.datetime.strptime(s, fmt).timestamp()
        except ValueError:
            continue
    try:
        return dt.datetime.fromisoformat(s).timestamp()
    except ValueError:
        raise ValueError(f"can't read the date {value!r} (use YYYY-MM-DD)") from None


def _filters(friend, author, since, until) -> tuple[str, list]:
    where, args = [], []
    if friend:
        where.append("m.friend = ? COLLATE NOCASE")
        args.append(friend)
    if author in ("me", "them"):
        where.append("m.author = ?")
        args.append(author)
    if (s := _ts(since)) is not None:
        where.append("m.ts >= ?")
        args.append(s)
    if (u := _ts(until)) is not None:
        where.append("m.ts < ?")
        args.append(u)
    return ("".join(f" AND {w}" for w in where)), args


def _row(r: dict, me_name: str) -> dict:
    text = r["text"]
    if len(text) > MAX_TEXT:
        text = text[:MAX_TEXT] + "…"
    return {"id": r["id"], "ts": r["ts"], "friend": r["friend"], "author": r["author"],
            "name": me_name if r["author"] == "me" else r["friend"], "text": text,
            "by_connor": bool(r.get("by_connor"))}


def _neighbors(r: dict, before: int, after: int) -> tuple[list[dict], list[dict]]:
    pre = db.query_sync("SELECT id, friend, author, text, ts, by_connor FROM persona_messages WHERE channel_id = "
                        "(SELECT channel_id FROM persona_messages WHERE id = ?) AND ts < ? "
                        "ORDER BY ts DESC LIMIT ?", (r["id"], r["ts"], before)) if before else []
    post = db.query_sync("SELECT id, friend, author, text, ts, by_connor FROM persona_messages WHERE channel_id = "
                         "(SELECT channel_id FROM persona_messages WHERE id = ?) AND ts > ? "
                         "ORDER BY ts ASC LIMIT ?", (r["id"], r["ts"], after)) if after else []
    return list(reversed(pre)), post


# --------------------------------------------------------------------------- public API
def search(query: str, friend: str | None = None, author: str | None = None, since=None, until=None,
           order: str = "newest", limit: int = 20, context: int = 1, me_name: str = "me") -> dict:
    st = ensure_index()
    fq = _fts_query(query)
    where, args = _filters(friend, author, since, until)
    order_sql = {"newest": "m.ts DESC", "oldest": "m.ts ASC", "relevance": "f.score"}.get(order, "m.ts DESC")
    limit = max(1, min(int(limit), 100))
    context = max(0, min(int(context), 5))
    t0 = time.perf_counter()
    # Evaluate the full-text MATCH once (MATERIALIZED) and join afterwards. Without this,
    # "ORDER BY ts LIMIT n" lets SQLite walk the whole messages table in time order and
    # probe the FTS index per row - minutes on a 1.5M-row history.
    cte = ("WITH f AS MATERIALIZED (SELECT rowid AS rid, bm25(persona_fts) AS score FROM persona_fts "
           "WHERE persona_fts MATCH ?) ")
    # CROSS JOIN pins the join order in SQLite: matches outer, messages looked up by
    # primary key. Otherwise the planner may scan all messages and probe the
    # (unindexed) materialized match list for each one.
    base = f"FROM f CROSS JOIN persona_messages m ON m.id = f.rid WHERE 1=1{where}"
    rows = db.query_sync(f"{cte}SELECT m.id, m.friend, m.author, m.text, m.ts, m.by_connor {base} ORDER BY {order_sql} LIMIT ?",
                         [fq, *args, limit])
    total = db.query_sync(f"{cte}SELECT COUNT(*) AS n FROM (SELECT 1 {base} LIMIT 100000)", [fq, *args])[0]["n"]
    years = db.query_sync(f"{cte}SELECT strftime('%Y', m.ts, 'unixepoch', 'localtime') AS y, COUNT(*) AS n {base} "
                          f"GROUP BY y ORDER BY y", [fq, *args]) if total else []
    hits = []
    for r in rows:
        pre, post = _neighbors(r, context, context)
        hits.append({**_row(r, me_name), "before": [_row(x, me_name) for x in pre],
                     "after": [_row(x, me_name) for x in post]})
    return {"query": query, "fts": fq, "total": total, "total_capped": total >= 100000,
            "by_year": {y["y"]: y["n"] for y in years}, "hits": hits,
            "ms": round((time.perf_counter() - t0) * 1000), "index": st}


def around(friend: str, when, count: int = 40, direction: str = "around", me_name: str = "me") -> dict:
    ts = _ts(when)
    if ts is None:
        raise ValueError("need a date")
    count = max(1, min(int(count), 200))
    args = [friend]
    if direction == "before":
        rows = list(reversed(db.query_sync(
            "SELECT id, friend, author, text, ts, by_connor FROM persona_messages WHERE friend = ? COLLATE NOCASE AND ts < ? "
            "ORDER BY ts DESC LIMIT ?", [*args, ts, count])))
    elif direction == "after":
        rows = db.query_sync(
            "SELECT id, friend, author, text, ts, by_connor FROM persona_messages WHERE friend = ? COLLATE NOCASE AND ts >= ? "
            "ORDER BY ts ASC LIMIT ?", [*args, ts, count])
    else:
        half = count // 2
        pre = db.query_sync("SELECT id, friend, author, text, ts, by_connor FROM persona_messages WHERE friend = ? "
                            "COLLATE NOCASE AND ts < ? ORDER BY ts DESC LIMIT ?", [*args, ts, half])
        post = db.query_sync("SELECT id, friend, author, text, ts, by_connor FROM persona_messages WHERE friend = ? "
                             "COLLATE NOCASE AND ts >= ? ORDER BY ts ASC LIMIT ?", [*args, ts, count - half])
        rows = list(reversed(pre)) + post
    return {"friend": friend, "when": when, "direction": direction, "messages": [_row(r, me_name) for r in rows]}


def format_lines(msgs: list[dict]) -> list[str]:
    out = []
    for m in msgs:
        stamp = dt.datetime.fromtimestamp(m["ts"]).strftime("%Y-%m-%d %H:%M")
        out.append(f"[{stamp}] {m['name']}: {m['text']}")
    return out
