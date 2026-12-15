"""Dev check: how often the user laughs (lol/lmao/haha) vs how often the persona does."""
import collections
import json
import re
import sqlite3
import sys
from pathlib import Path

DB = Path(__file__).resolve().parents[1] / "data" / "connor.sqlite3"
L = re.compile(r"\b(lo+l+|lolo+l|lmf?ao+|ha(?:ha)+|xd+)\b", re.I)

db = sqlite3.connect(DB)
print("authors:", db.execute("select author, count(*) from persona_messages group by author "
                             "order by 2 desc limit 6").fetchall())
me_author = sys.argv[1] if len(sys.argv) > 1 else None
if not me_author:
    me_author = db.execute("select author from persona_messages group by author order by count(*) desc").fetchone()[0]
# the owner's own lines only: Connor's replies sent in their name are marked by_connor (a DB older than that has no column)
own = " and by_connor is not 1" if "by_connor" in {r[1] for r in db.execute("pragma table_info(persona_messages)")} else ""
me = [r[0] or "" for r in db.execute(f"select text from persona_messages where author=?{own}", (me_author,))]
print(f"user ({me_author}) msgs: {len(me)}, with laugh: {sum(1 for t in me if L.search(t))} "
      f"({100 * sum(1 for t in me if L.search(t)) / max(1, len(me)):.1f}%)")
print("  ", collections.Counter(m.group(1).lower() for t in me for m in L.finditer(t)).most_common(6))
print("persona_log actions:", collections.Counter(r[0] for r in db.execute("select action from persona_log")))
sent = []
for action, m in db.execute("select action, messages from persona_log where messages is not null"):
    if action in ("incoming",):
        continue
    try:
        v = json.loads(m)
        sent += [x if isinstance(x, str) else (x.get("text") or "") for x in (v if isinstance(v, list) else [v])]
    except Exception:
        sent.append(str(m))
sent = [s for s in sent if s]
print(f"persona msgs: {len(sent)}, with laugh: {sum(1 for t in sent if L.search(t))} "
      f"({100 * sum(1 for t in sent if L.search(t)) / max(1, len(sent)):.1f}%)")
print("  ", collections.Counter(m.group(1).lower() for t in sent for m in L.finditer(t)).most_common(6))
for t in sent[-20:]:
    print("   >", t[:90])

if "--simulate" in sys.argv:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "core"))
    from connor.modules.discord.persona import generate as g
    changed = [(t, g.limit_laughter([t], False)) for t in sent if g.has_laugh(t)]
    kept = sum(1 for t in sent if not g.has_laugh(t))
    after = [m for _, (ms, _) in changed for m in ms]
    print(f"\nsimulated with no laugh allowed: {len(changed)} laughing msgs -> {len(after)} kept "
          f"(laugh-only would regenerate: {sum(1 for _, (_, r) in changed if r)}), "
          f"still laughing mid-sentence: {sum(1 for m in after if g.has_laugh(m))}")
    for t, (ms, r) in changed[-12:]:
        print(f"   {t[:50]!r:55} -> {'REGENERATE' if r else ms}")
