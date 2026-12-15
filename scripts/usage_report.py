"""Dev check: aggregate token usage already recorded in chat_log (agent turns) and
persona_log counts. Prints numbers only."""
import json
import sqlite3
import sys
from collections import defaultdict
from pathlib import Path

DB = Path(__file__).resolve().parents[1] / "data" / "connor.sqlite3"
con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
agg = defaultdict(lambda: defaultdict(int))
n = 0
for (meta,) in con.execute("SELECT meta FROM chat_log WHERE role='assistant'"):
    try:
        m = json.loads(meta or "{}")
    except ValueError:
        continue
    u = m.get("usage") or {}
    a = agg[m.get("model", "?")]
    a["turns"] += 1
    for k in ("input_tokens", "output_tokens", "cache_read_input_tokens"):
        a[k] += int(u.get(k) or 0)
    n += 1
print("agent turns:", n)
for model, a in agg.items():
    print(model, dict(a))
try:
    for row in con.execute("SELECT action, COUNT(*) FROM persona_log GROUP BY action"):
        print("persona_log", row)
except sqlite3.Error as e:
    print("persona_log:", e, file=sys.stderr)
