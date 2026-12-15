"""Dev check: emoji usage in the user's own imported messages (counts only)."""
import re
import sqlite3
from collections import Counter
from pathlib import Path

DB = Path(__file__).resolve().parents[1] / "data" / "connor.sqlite3"
con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
# the owner's own lines only: Connor's replies sent in their name are marked by_connor (a DB older than that has no column)
own = " AND by_connor IS NOT 1" if "by_connor" in {r[1] for r in con.execute("PRAGMA table_info(persona_messages)")} else ""
rows = con.execute(f"SELECT text FROM persona_messages WHERE author='me'{own} ORDER BY ts DESC LIMIT 60000").fetchall()
UNI = re.compile("[\U0001F300-\U0001FAFF☀-➿]")
CUSTOM = re.compile(r"<a?:(\w{2,32}):\d+>|(?<![\w<]):(\w{2,32}):(?!\d)")
uni, custom, with_uni, with_custom = Counter(), Counter(), 0, 0
for (t,) in rows:
    u = UNI.findall(t)
    c = [a or b for a, b in CUSTOM.findall(t)]
    uni.update(u)
    custom.update(c)
    with_uni += bool(u)
    with_custom += bool(c)
n = len(rows)
print(f"messages={n} with_unicode_emoji={with_uni} ({100*with_uni/n:.1f}%) with_custom={with_custom} ({100*with_custom/n:.1f}%)")
print("top unicode:", uni.most_common(8))
print("top custom:", custom.most_common(15))
