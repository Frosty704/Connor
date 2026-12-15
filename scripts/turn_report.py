"""Dev report: the last N chat turns - user text, every tool call (input + result head), and token usage.

    python scripts/turn_report.py [--since "YYYY-MM-DD HH:MM"] [--turns N]
"""
import argparse
import json
import sqlite3
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ap = argparse.ArgumentParser()
ap.add_argument("--since", default="")
ap.add_argument("--turns", type=int, default=3)
a = ap.parse_args()
db = sqlite3.connect(ROOT / "data" / "connor.sqlite3")
db.row_factory = sqlite3.Row
tables = [r[0] for r in db.execute("select name from sqlite_master where type='table'")]
print("tables:", [t for t in tables if t.startswith(("chat", "usage", "llm"))])
since = time.mktime(time.strptime(a.since, "%Y-%m-%d %H:%M")) if a.since else time.time() - 3 * 3600
cols = [r[1] for r in db.execute("pragma table_info(chat_log)")]
print("chat_log cols:", cols)
rows = db.execute("select * from chat_log where ts >= ? order by ts", (since,)).fetchall()
for r in rows:
    d = dict(r)
    meta = d.get("meta")
    try:
        meta = json.loads(meta) if meta else {}
    except ValueError:
        meta = {}
    when = time.strftime("%H:%M:%S", time.localtime(d["ts"]))
    text = str(d.get("text") or d.get("content") or "")
    if d.get("role") == "tool":
        print(f"{when} TOOL {meta.get('name')} input={json.dumps(meta.get('input'), ensure_ascii=False)[:300]}")
        print(f"         -> {str(meta.get('summary') or text)[:300]}")
    elif d.get("role") in ("user", "assistant"):
        u = meta.get("usage")
        print(f"{when} {d['role'].upper()}: {text[:300]}" + (f"\n         usage={u} model={meta.get('model')}" if u else ""))
for t in tables:
    if "usage" in t:
        ucols = [r[1] for r in db.execute(f"pragma table_info({t})")]
        print(f"== {t} {ucols}")
        tcol = "ts" if "ts" in ucols else ucols[0]
        for r in db.execute(f"select * from {t} where {tcol} >= ? order by {tcol}", (since,)).fetchall():
            print("  ", dict(r))
