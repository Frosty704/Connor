"""The held-out dataset: (the chat before + the incoming message) -> what the OWNER actually replied.

Only text read from a sqlite connection (a temp COPY of connor.sqlite3: `mark_connor` writes to it) and the standard
library. Nothing here imports Connor, except the optional topic check the caller passes in.

Truth rules:
  * Only the owner's own typed replies count. Anything Connor sent in the owner's name is excluded: lines matching a
    persona_log auto_sent / draft_sent / group_sent text (same chat, within an hour either side, case and spacing
    ignored, a DM prefix removed), lines of a group that carry a `via` marker, and any row already marked by_connor.
    The match is deliberately wide: dropping a real line of the owner's by mistake costs a case, keeping one of
    Connor's would make the truth an imitation of itself.
  * A reply (a burst: the owner's lines at most 5 minutes apart) that has ANY such line is dropped whole.
  * Held out by time: every case starts at or after `cutoff`. The pool of other real replies (the yardstick and the
    ceiling in scoring.py) comes only from before it.

Friends are labelled F1, F2... by how many messages the owner sent them, so no name is written anywhere.
"""
from __future__ import annotations

import bisect
import hashlib
import json
import random
import re
import sqlite3
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

SENT_ACTIONS = ("auto_sent", "draft_sent", "group_sent")
WINDOW_BEFORE_S, WINDOW_AFTER_S = 3600, 3600       # a stored line this close to a sent line of the same words is Connor's
REPLY_GAP_S = 300                                   # a burst: the owner's lines within 5 minutes of each other
MAX_LAG_S = 1800                                    # the burst starts within this of the friend's last message
LOOKBACK_S = 7 * 86400                              # chat kept from before the cut, so the first cases have context
QUOTE_MIN_CHARS = 25                                # a truth line this long found word for word in a profile file is skipped


# ---------------------------------------------------------------------------------------------- small helpers
def norm_name(s: Any) -> str:
    """'@Name#0420 ' -> 'name' (the same rule as connor.personas.retrieve.norm_name)."""
    s = str(s or "").replace("\u00a0", " ").strip().lstrip("@").strip()
    return re.sub(r"#\d{1,4}$", "", s).strip().casefold()


def norm_text(s: Any) -> str:
    return " ".join(str(s or "").lower().split())


def short_hash(*parts: Any) -> str:
    return hashlib.sha1(":".join(str(p) for p in parts).encode("utf-8")).hexdigest()[:8]


def strip_prefix(prefix: str, text: str) -> str:
    return text[len(prefix):].lstrip() if prefix and text.startswith(prefix) else text


def text_of(messages: Iterable[str]) -> str:
    return "\n".join(m.strip() for m in messages if m and m.strip())


def eligible(texts: list[str]) -> bool:
    """Something a person actually wrote: not empty, not only an attachment, a link or punctuation."""
    t = text_of(texts)
    return bool(t) and t != "[attachment]" and bool(re.search(r"[^\W_]", t)) and not re.fullmatch(r"(https?://\S+\s*)+", t)


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


# ---------------------------------------------------------------------------------------------- Connor's own lines
@dataclass
class SentIndex:
    by_friend: dict = field(default_factory=dict)       # friend key -> {text: [ts, ...]}
    anywhere: dict = field(default_factory=dict)        # text -> [ts, ...]: sent to a group, could be said in any chat
    lines: int = 0


def sent_index(conn: sqlite3.Connection, prefixes: dict[str, str] | None = None) -> SentIndex:
    """What Connor sent in the owner's name, from persona_log (auto_sent, draft_sent, group_sent) and from the
    `via` column of the group messages. `prefixes`: friend key -> the DM prefix the bridge adds, removed here."""
    prefixes = prefixes or {}
    idx = SentIndex()

    def add(book: dict, text: str, ts: float) -> None:
        book.setdefault(text, []).append(ts)
        idx.lines += 1

    marks = ",".join("?" * len(SENT_ACTIONS))
    for friend, ts, messages, action in conn.execute(
            f"SELECT friend, ts, messages, action FROM persona_log WHERE action IN ({marks})", SENT_ACTIONS):
        try:
            msgs = json.loads(messages or "[]")
        except ValueError:
            continue
        key = norm_name(friend)
        for m in msgs if isinstance(msgs, list) else []:
            t = norm_text(strip_prefix(prefixes.get(key, ""), str(m)))
            if not t or re.match(r"^\[(gif|image|card)\b", t):
                continue
            add(idx.anywhere if action == "group_sent" else idx.by_friend.setdefault(key, {}), t, float(ts or 0))
    gm = _columns(conn, "persona_group_messages") if _table(conn, "persona_group_messages") else set()
    if "via" in gm:
        for text, ts in conn.execute("SELECT text, ts FROM persona_group_messages WHERE via IS NOT NULL AND via <> ''"):
            add(idx.anywhere, norm_text(text), float(ts or 0))
    for v in idx.by_friend.values():
        for ts in v.values():
            ts.sort()
    for ts in idx.anywhere.values():
        ts.sort()
    return idx


def _table(conn: sqlite3.Connection, name: str) -> bool:
    return bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone())


def _near(times: list[float], ts: float) -> bool:
    i = bisect.bisect_left(times, ts - WINDOW_AFTER_S)         # a sent line at S explains a stored line at ts in [S-BEFORE, S+AFTER]
    return i < len(times) and times[i] <= ts + WINDOW_BEFORE_S


def is_connor_line(idx: SentIndex, friend: str, text: str, ts: float, prefix: str = "") -> bool:
    t = norm_text(strip_prefix(prefix, str(text or "")))
    if not t:
        return False
    for book in (idx.by_friend.get(norm_name(friend), {}), idx.anywhere):
        if t in book and _near(book[t], ts):
            return True
    return False


def mark_connor(conn: sqlite3.Connection, prefixes: dict[str, str] | None = None) -> int:
    """Set persona_messages.by_connor = 1 on every owner line that matches something Connor sent (see the
    module doc), and on a `via` marked row if that column exists. `conn` must be a COPY of the database: this
    writes. By_connor rows are what Connor's own retrieval already leaves out, so marking in the copy keeps them out
    of the example index, the emoji habits and the older-moments search too. Returns how many rows are marked."""
    prefixes = prefixes or {}
    cols = _columns(conn, "persona_messages")
    if "by_connor" not in cols:
        conn.execute("ALTER TABLE persona_messages ADD COLUMN by_connor INTEGER")
    idx = sent_index(conn, prefixes)
    ids: list[int] = []
    if idx.lines:
        first = min([ts[0] for v in idx.by_friend.values() for ts in v.values()] +
                    [ts[0] for ts in idx.anywhere.values()] or [0.0]) - WINDOW_BEFORE_S
        for rid, friend, text, ts in conn.execute(
                "SELECT id, friend, text, ts FROM persona_messages WHERE author='me' AND by_connor IS NOT 1 AND ts >= ?", (first,)):
            if is_connor_line(idx, friend, text, float(ts), prefixes.get(norm_name(friend), "")):
                ids.append(rid)
    if "via" in cols:
        ids += [r[0] for r in conn.execute("SELECT id FROM persona_messages WHERE author='me' AND via IS NOT NULL AND via <> '' "
                                           "AND by_connor IS NOT 1")]
    ids = sorted(set(ids))
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        conn.execute(f"UPDATE persona_messages SET by_connor = 1 WHERE id IN ({','.join('?' * len(chunk))})", chunk)
    conn.commit()
    return len(ids)


# ---------------------------------------------------------------------------------------------- reading rows
def load_rows(conn: sqlite3.Connection, since: float, until: float | None = None) -> list[dict]:
    """The stored messages in [since, until), oldest first, as the prompt code wants them."""
    sql = ("SELECT friend, author, text, ts, msg_id, source, by_connor FROM persona_messages WHERE ts >= ?"
           + (" AND ts < ?" if until is not None else "") + " ORDER BY ts, id")
    out = []
    for friend, author, text, ts, mid, source, by_connor in conn.execute(sql, (since,) if until is None else (since, until)):
        if str(source or "").endswith(":nots"):
            continue                                    # a line with no real time can't be held out by time
        out.append({"friend": friend or "", "author": author, "text": text or "", "ts": float(ts), "id": mid,
                    "by_connor": bool(by_connor)})
    return out


class Chats:
    """Rows grouped by friend (a friend saved under two spellings is one chat), oldest first, with bisect lookups."""

    def __init__(self, rows: Iterable[dict]):
        self.rows: dict[str, list[dict]] = {}
        for r in rows:
            self.rows.setdefault(norm_name(r["friend"]), []).append(r)
        for v in self.rows.values():
            v.sort(key=lambda r: r["ts"])
        self._ts = {k: [r["ts"] for r in v] for k, v in self.rows.items()}

    def name(self, key: str) -> str:
        c = Counter(r["friend"] for r in self.rows.get(key, []) if r["friend"])
        return c.most_common(1)[0][0] if c else key

    def before(self, key: str, ts: float, n: int) -> list[dict]:
        """The last n messages strictly before ts, shaped like store.recent_for_friend's (oldest first)."""
        rows = self.rows.get(key, [])
        hi = bisect.bisect_left(self._ts.get(key, []), ts)
        return [{"author": r["author"], "name": r["friend"] if r["author"] == "them" else None, "text": r["text"], "ts": r["ts"],
                 "id": r["id"], "by_connor": r["by_connor"], "local": True} for r in rows[max(0, hi - n):hi]]


def bursts(rows: list[dict]) -> list[dict]:
    """One friend's rows (oldest first) -> the owner's bursts, each with the friend's message(s) just before it:
    {ts, texts, connor, incoming (friend's texts), incoming_ts}. incoming is [] when nothing of the friend's
    came within MAX_LAG_S before the burst."""
    out = []
    i = 0
    while i < len(rows):
        if rows[i]["author"] != "me":
            i += 1
            continue
        j = i
        while j + 1 < len(rows) and rows[j + 1]["author"] == "me" and rows[j + 1]["ts"] - rows[j]["ts"] <= REPLY_GAP_S:
            j += 1
        inc: list[str] = []
        inc_ts = 0.0
        if i > 0 and rows[i - 1]["author"] == "them" and 0 <= rows[i]["ts"] - rows[i - 1]["ts"] <= MAX_LAG_S:
            k = i - 1
            while k - 1 >= 0 and rows[k - 1]["author"] == "them" and rows[k]["ts"] - rows[k - 1]["ts"] <= REPLY_GAP_S:
                k -= 1
            inc = [r["text"] for r in rows[k:i]]
            inc_ts = rows[i - 1]["ts"]
        out.append({"ts": rows[i]["ts"], "texts": [r["text"] for r in rows[i:j + 1]],
                    "connor": any(r["by_connor"] for r in rows[i:j + 1]), "incoming": inc, "incoming_ts": inc_ts})
        i = j + 1
    return out


def runs(rows: list[dict], author: str = "them") -> list[list[str]]:
    """One friend's rows (oldest first) -> that author's lines grouped like a burst (lines within REPLY_GAP_S)."""
    out: list[list[str]] = []
    prev_ts = None
    for r in rows:
        if r["author"] != author:
            prev_ts = None
            continue
        if prev_ts is not None and r["ts"] - prev_ts <= REPLY_GAP_S:
            out[-1].append(r["text"])
        else:
            out.append([r["text"]])
        prev_ts = r["ts"]
    return out


def train_pool(conn: sqlite3.Connection, cutoff: float, limit_rows: int = 150_000) -> list[list[str]]:
    """Other real replies of the owner from before `cutoff` (the newest `limit_rows` messages before it), Connor's
    lines left out. The yardstick and the ceiling of scoring.py."""
    return train_pools(conn, cutoff, limit_rows)[0]


def train_pools(conn: sqlite3.Connection, cutoff: float, limit_rows: int = 150_000) -> tuple[list[list[str]], list[list[str]]]:
    """(the owner's real replies, the friends' messages) from before `cutoff`. The friends' are the population
    Burrows's Delta measures the owner against: what other writers in these chats sound like."""
    owner, friends = train_pools_timed(conn, cutoff, limit_rows)
    return [texts for _, texts in owner], friends


def train_pools_timed(conn: sqlite3.Connection, cutoff: float, limit_rows: int = 150_000
                      ) -> tuple[list[tuple[float, list[str]]], list[list[str]]]:
    """Like train_pools, but each of the owner's replies comes with the time it began: [(ts, messages)], in the same
    order. The time is what lets a window of recent replies be cut from the pool (recent_window)."""
    rows = []
    for friend, author, text, ts, mid, source, by_connor in conn.execute(
            "SELECT friend, author, text, ts, msg_id, source, by_connor FROM persona_messages WHERE ts < ? "
            "ORDER BY ts DESC LIMIT ?", (cutoff, int(limit_rows))):
        if not str(source or "").endswith(":nots"):
            rows.append({"friend": friend or "", "author": author, "text": text or "", "ts": float(ts), "id": mid,
                         "by_connor": bool(by_connor)})
    chats = Chats(rows)
    owner = [(b["ts"], b["texts"]) for v in chats.rows.values() for b in bursts(v) if not b["connor"] and eligible(b["texts"])]
    friends = [t for v in chats.rows.values() for t in runs(v, "them") if eligible(t)]
    return owner, friends


# ---------------------------------------------------------------------------------------------- the recent window
CALIB_DAYS = 60                 # the owner's replies from this many days before the cut: the calibration block and the noise
CALIB_MIN_REPLIES = 300         # fewer than this in the window and it is widened (a rate over fewer is mostly noise)


@dataclass
class Window:
    """The owner's real replies from the last `days` days BEFORE the cut (the whole pool when `days` is None)."""
    replies: list[list[str]]
    asked: float                # what was asked for (0 = the whole pre-cut pool)
    days: float | None          # the span really used; None = the whole pool
    pool: int                   # replies in the whole pre-cut pool
    warning: str = ""           # set when the window had to be widened or is the whole pool for want of replies

    def describe(self) -> str:
        span = "the whole pre-cut history" if self.days is None else f"the last {self.days:g} days before the cut"
        return f"{len(self.replies)} of {self.pool} real replies from {span}"

    def info(self) -> dict:
        return {"asked_days": self.asked, "days": self.days, "replies": len(self.replies), "pool_replies": self.pool,
                "widened": bool(self.warning), "warning": self.warning}


def recent_window(pool: list[list[str]], stamps: list[float], cutoff: float, days: float = CALIB_DAYS,
                  min_replies: int = CALIB_MIN_REPLIES) -> Window:
    """The pool's replies with `cutoff - days <= ts < cutoff`. `stamps[i]` is when `pool[i]` began. Only the time before
    the cut counts, so no held-out reply can be in it whatever the pool holds. Fewer than `min_replies`: the span doubles
    until there are enough or it covers the whole pool (then that is used, with a warning). days <= 0, or a pool with no
    times (a character's saved lines), is the whole pool, no warning."""
    if len(stamps) != len(pool) or not pool:
        return Window(list(pool), max(0.0, float(days)), None, len(pool))      # no times: nothing to cut by
    before = [(r, t) for r, t in zip(pool, stamps) if t < cutoff]                # never a reply from the cut on, whatever the pool holds
    n = len(before)
    if days <= 0:
        return Window([r for r, _ in before], 0.0, None, n)
    span, asked, first = float(days), float(days), None
    while True:
        picked = [r for r, t in before if cutoff - span * 86400 <= t]
        first = len(picked) if first is None else first
        if len(picked) >= min_replies:
            note = "" if span == asked else (f"only {first} real replies in the {asked:g} days before the cut (want {min_replies}): "
                                              f"widened to {span:g} days")
            return Window(picked, asked, span, n, note)
        if not before or cutoff - span * 86400 <= min(t for _, t in before):
            return Window([r for r, _ in before], asked, None, n,
                          f"only {n} real replies before the cut in all (want {min_replies}): using all of them, not a recent window")
        span *= 2


# ---------------------------------------------------------------------------------------------- cases
@dataclass
class Case:
    id: str                      # a hash of (friend, time): stable between runs and seeds, never a message id
    label: str                   # F1, F2...
    ts: float                    # when the owner's reply began
    reference: list[str]         # the owner's real messages: the truth
    incoming: list[str]          # the friend's message(s) it answers
    incoming_ts: float = 0.0
    friend_key: str = ""         # in memory only: never written out
    friend: str = ""             # the real name, same

    def public(self) -> dict:
        return {"id": self.id, "friend": self.label, "ts": self.ts, "incoming": self.incoming, "reference": self.reference}


@dataclass
class Dataset:
    cases: list[Case]
    pool: list[list[str]]
    chats: Chats
    cutoff: float
    seed: int
    pool_ts: list = field(default_factory=list)        # when each reply of `pool` began (same order; empty for a character)
    window: Window | None = None                       # the recent part of the pool: set by the caller (recent_window)
    kind: str = "owner"
    skipped: Counter = field(default_factory=Counter)
    per_friend: dict = field(default_factory=dict)
    connor_marked: int = 0
    friends: int = 0
    candidates: int = 0
    population: list = field(default_factory=list)     # the friends' messages before the cut: Delta's population
    labels: dict = field(default_factory=dict)         # friend key -> F1, F2... (in memory only: the keys are names)

    def truth(self) -> list[list[str]]:
        return [c.reference for c in self.cases]


def friend_labels(counts: dict[str, int]) -> dict[str, str]:
    """friend key -> F1, F2... by the owner's message count (ties by a hash), so a label is the same between runs."""
    order = sorted(counts, key=lambda k: (-counts[k], short_hash(k)))
    return {k: f"F{i}" for i, k in enumerate(order, 1)}


def owner_counts(conn: sqlite3.Connection) -> dict[str, int]:
    """friend key -> how many messages the owner typed to that friend over the WHOLE history (Connor's lines left out).
    Labels made from this don't move with --holdout-days or --cutoff, so `--friend-label F2` means the same friend in
    every run. A friend saved under two spellings is one key."""
    where = "author='me'" + (" AND by_connor IS NOT 1" if "by_connor" in _columns(conn, "persona_messages") else "")
    out: Counter = Counter()
    for friend, n in conn.execute(f"SELECT friend, COUNT(*) FROM persona_messages WHERE {where} GROUP BY friend"):
        out[norm_name(friend)] += n
    return dict(out)


def stratified(by_friend: dict[str, list[Case]], n: int, rng: random.Random) -> list[Case]:
    """About n/k from each of k friends: one with fewer gives all it has and the rest share what is left."""
    pools = {k: list(v) for k, v in by_friend.items() if v}
    for v in pools.values():
        rng.shuffle(v)
    chosen: dict[str, list[Case]] = {k: [] for k in pools}
    left = n
    while left > 0 and any(pools.values()):
        live = [k for k in sorted(pools) if pools[k]]
        share = max(1, left // len(live))
        for k in live:
            take = min(share, left, len(pools[k]))
            chosen[k] += pools[k][:take]
            pools[k] = pools[k][take:]
            left -= take
            if left <= 0:
                break
    return sorted((c for v in chosen.values() for c in v), key=lambda c: c.ts)


def build_dataset(conn: sqlite3.Connection, *, cutoff: float, n: int = 60, seed: int = 1,
                  prefixes: dict[str, str] | None = None, topic_check: Callable[[str], bool] | None = None,
                  quote_text: str = "", only_ids: set[str] | None = None, friend_labels_from: dict[str, int] | None = None,
                  pool_rows: int = 150_000, min_per_friend: int = 1, only_labels: set[str] | None = None) -> Dataset:
    """Cases from the copy in `conn` (already through mark_connor). topic_check(text) -> True skips a private topic
    (the caller wires it to the persona's own classifier, or None). quote_text: lower-cased text of the profile
    files; a truth line of QUOTE_MIN_CHARS or more found in it is skipped (the profile saw it). only_ids: reuse a
    stored dataset's cases (by id) instead of sampling. only_labels: keep only these friends ({"F1", "F3"}); the
    labels come from `friend_labels_from` (see owner_counts) when it is given."""
    rows = load_rows(conn, cutoff - LOOKBACK_S)
    chats = Chats(rows)
    counts = friend_labels_from or {k: sum(1 for r in v if r["author"] == "me") for k, v in chats.rows.items()}
    labels = friend_labels(counts)
    skipped: Counter = Counter()
    by_friend: dict[str, list[Case]] = {}
    total = 0
    for key, v in chats.rows.items():
        for b in bursts(v):
            if b["ts"] < cutoff:
                continue
            total += 1
            cid = short_hash(key, b["ts"])
            if only_ids is not None and cid not in only_ids:
                continue
            if only_labels and labels.get(key) not in only_labels:
                continue
            if b["connor"]:
                skipped["sent by Connor"] += 1
                continue
            if not b["incoming"]:
                skipped["no friend message just before"] += 1
                continue
            if not eligible(b["texts"]) or not eligible(b["incoming"]):
                skipped["empty, link or attachment only"] += 1
                continue
            if topic_check is not None and topic_check(text_of(b["incoming"]) + "\n" + text_of(b["texts"])):
                skipped["private topic"] += 1
                continue
            if quote_text and any(len(norm_text(t)) >= QUOTE_MIN_CHARS and norm_text(t) in quote_text for t in b["texts"]):
                skipped["quoted in the profile files"] += 1
                continue
            by_friend.setdefault(key, []).append(Case(
                id=cid, label=labels.get(key, "F?"), ts=b["ts"], reference=b["texts"], incoming=b["incoming"],
                incoming_ts=b["incoming_ts"], friend_key=key, friend=chats.name(key)))
    for key in [k for k, v in by_friend.items() if len(v) < min_per_friend]:
        skipped["friend with too few cases"] += len(by_friend.pop(key))
    cases = (sorted((c for v in by_friend.values() for c in v), key=lambda c: c.ts) if only_ids is not None
             else stratified(by_friend, n, random.Random(f"{seed}:cases")))
    marked = conn.execute("SELECT COUNT(*) FROM persona_messages WHERE by_connor = 1").fetchone()[0]
    timed, population = train_pools_timed(conn, cutoff, pool_rows)
    pool = [texts for _, texts in timed]
    return Dataset(cases=cases, pool=pool, pool_ts=[ts for ts, _ in timed], chats=chats, cutoff=cutoff, seed=seed, skipped=skipped,
                   per_friend=dict(Counter(c.label for c in cases)), connor_marked=marked, friends=len(chats.rows),
                   candidates=total, population=population, labels=labels)


# ---------------------------------------------------------------------------------------------- files
def write_dataset(path: Path, ds: Dataset) -> None:
    """One header line, then a case per line. Holds the owner's real text: keep it under data\\research\\persona-quality."""
    path.parent.mkdir(parents=True, exist_ok=True)
    head = {"kind": "persona-bench-dataset", "source": ds.kind, "cutoff": ds.cutoff, "seed": ds.seed, "cases": len(ds.cases),
            "per_friend": ds.per_friend, "skipped": dict(ds.skipped), "connor_lines_marked": ds.connor_marked}
    with path.open("w", encoding="utf-8") as f:
        f.write(json.dumps(head, ensure_ascii=False) + "\n")
        for c in ds.cases:
            f.write(json.dumps(c.public(), ensure_ascii=False) + "\n")


def read_dataset(path: Path) -> tuple[dict, list[dict]]:
    lines = path.read_text(encoding="utf-8").splitlines()
    return json.loads(lines[0]), [json.loads(x) for x in lines[1:] if x.strip()]


# ---------------------------------------------------------------------------------------------- a character
def character_dataset(rows: list[dict], n: int, seed: int, holdout: float = 0.2) -> tuple[list[Case], list[list[str]], list[dict]]:
    """A character profile has no chats, only its own saved lines (examples.jsonl: {context, line}). Those are the
    only ground truth it has. Holds out up to `holdout` of them (at most n, always at least one and never all of
    them), returns (cases, the remaining lines as the style pool, the rows the profile may keep in the run).
    Every case is its line's context as the incoming message and the line as the truth."""
    good = [r for r in rows if str(r.get("line") or "").strip()]
    seen, uniq = set(), []
    for r in good:
        k = norm_text(r["line"])
        if k not in seen:
            seen.add(k)
            uniq.append(r)
    if len(uniq) < 2:
        raise ValueError("a character needs at least 2 saved lines to hold one out")
    order = list(range(len(uniq)))
    random.Random(f"{seed}:character").shuffle(order)
    k = max(1, min(n, int(len(uniq) * holdout), len(uniq) - 1))
    held = {order[i] for i in range(k)}
    cases = []
    for i in sorted(held):
        r = uniq[i]
        ctx = str(r.get("context") or "").strip()
        cases.append(Case(id=short_hash("character", norm_text(r["line"])), label="C1", ts=float(i), reference=[str(r["line"]).strip()],
                          incoming=[ctx or "hey"], friend="a friend", friend_key="a friend"))
    kept = [uniq[i] for i in range(len(uniq)) if i not in held]
    return cases, [[str(r["line"]).strip()] for r in kept], kept
