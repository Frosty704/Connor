"""Tool search over the last N days, from the chat log. Read only (the database is opened with mode=ro); tool
names and the model's search queries only, never message text. Not in release zips (scripts\\dev\\).

    core\\.venv\\Scripts\\python -I -X utf8 scripts\\dev\\toolsearch_report.py [days] [--db path]    days: 14

Rows come from `chat_log` (conversation 'general'). A turn starts at its user row: turn ids restart every
session, so grouping by turn_id would merge turns of different sessions.

Shown: turns that used tools and how many of them searched; searches per searching turn; for the searches
logged with timings (meta.search, written since tool learning step 1): query_ms (the model writing the query)
and search_ms (the search itself) as median and p90, empty results, errors; and, per turn, which returned tools
were then called (used) and which never were (unused), with the tools most often returned and not used.
Searches logged before that have no timings or results and are only counted.

Not in this report: the deferred tools a turn called without any search, and the model iterations. They are in
the one line per turn in data\\logs\\connor.log:  tool search: N searches, T ms, used [...], unused [...], direct [...].
"""
import json
import os
import sqlite3
import statistics
import sys
import time
from collections import Counter

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import ROOT  # noqa: E402

SEARCH_PREFIX = "tool_search"


def pct(values, p):
    """Nearest-rank percentile; None for no values."""
    if not values:
        return None
    s = sorted(values)
    return s[max(0, -(-len(s) * p // 100) - 1)]


def stat(values):
    if not values:
        return "no data"
    return f"median {statistics.median(values):g} ms, p90 {pct(values, 90)} ms, max {max(values)} ms (n={len(values)})"


def load(db_path, days):
    d = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    d.row_factory = sqlite3.Row
    cols = {r["name"] for r in d.execute("PRAGMA table_info(chat_log)")}
    where = "COALESCE(conv,'general')='general' AND " if "conv" in cols else ""
    rows = d.execute(f"SELECT id, role, text, meta FROM chat_log WHERE {where}ts >= ? AND role IN ('user','tool') "
                     "ORDER BY id", (time.time() - days * 86400,)).fetchall()
    d.close()
    turns, cur = [], None
    for r in rows:
        if r["role"] == "user":
            cur = []
            turns.append(cur)
        elif cur is not None:                       # a tool row before the window's first user row: skipped
            try:
                meta = json.loads(r["meta"] or "{}")
            except ValueError:
                meta = {}
            cur.append((r["text"], meta if isinstance(meta, dict) else {}))
    return turns


def main(argv):
    days, db_path = 14, ROOT / "data" / "connor.sqlite3"
    args = list(argv)
    if "--db" in args:
        i = args.index("--db")
        db_path = args[i + 1]
        del args[i:i + 2]
    if args:
        days = float(args[0])
    turns = load(db_path, days)

    tool_turns = [t for t in turns if t]
    searching = [[m for n, m in t if n.startswith(SEARCH_PREFIX)] for t in tool_turns]
    searching = [s for s in searching if s]
    print(f"last {days:g} days: {len(turns)} turns, {len(tool_turns)} used tools, {len(searching)} of those searched")
    if not searching:
        print("no searches in that window")
        return
    n_searches = sum(len(s) for s in searching)
    per = Counter(len(s) for s in searching)
    print(f"searches: {n_searches} ({n_searches / len(searching):.2f} per searching turn); searches per turn: "
          + ", ".join(f"{k}: {per[k]}" for k in sorted(per)))

    timed = [m["search"] for s in searching for m in s if isinstance(m.get("search"), dict)]
    print(f"logged with timings: {len(timed)} of {n_searches}"
          + ("" if timed else " (none yet: rows from before tool learning step 1 have no timings)"))
    if not timed:
        return
    print("  search_ms:", stat([m["search_ms"] for m in timed if isinstance(m.get("search_ms"), int)]))
    print("  query_ms: ", stat([m["query_ms"] for m in timed if isinstance(m.get("query_ms"), int)]))
    print(f"  empty results: {sum(1 for m in timed if m.get('empty'))}, errors: {sum(1 for m in timed if m.get('error'))}, "
          f"no result back: {sum(1 for m in timed if not m.get('answered'))}")
    returned_n = [m.get("n_results", len(m.get("results") or [])) for m in timed if m.get("answered")]
    if returned_n:
        print(f"  tools returned per search: median {statistics.median(returned_n):g}, max {max(returned_n)}")

    used, unused = Counter(), Counter()
    for t in tool_turns:
        returned = list(dict.fromkeys(n for name, m in t if name.startswith(SEARCH_PREFIX)
                                      for n in (m.get("search") or {}).get("results") or []))
        if not returned:
            continue
        called = {name for name, _ in t if not name.startswith(SEARCH_PREFIX)}
        for n in returned:
            (used if n in called else unused)[n] += 1
    total = sum(used.values()) + sum(unused.values())
    if total:
        print(f"returned tools, counted once per turn: {total}; called later {sum(used.values())} "
              f"({100 * sum(used.values()) / total:.0f}%), never called {sum(unused.values())}")
        print("  most often returned and never called:", ", ".join(f"{n} x{c}" for n, c in unused.most_common(10)) or "-")
        print("  most often returned and called:      ", ", ".join(f"{n} x{c}" for n, c in used.most_common(10)) or "-")


if __name__ == "__main__":
    main(sys.argv[1:])
