"""Dev check: recent Discord bridge send failures (persona_log + log files)."""
import re
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
db = sqlite3.connect(ROOT / "data" / "connor.sqlite3")
print("== persona send_failed")
for r in db.execute("select datetime(ts,'unixepoch','localtime'), friend, substr(coalesce(reason,''),1,160), "
                    "substr(coalesce(meta,''),1,200) from persona_log where action='send_failed' order by ts desc limit 10"):
    print("  ", r)
pat = re.compile(r"discord_bridge.*(WARNING|ERROR|fail|couldn|not found|timed out|unconfirmed|exception)", re.I)
skip = re.compile(r"window not found on the bridge desktop")
for name in ("connor.log", "core-console.log"):
    p = ROOT / "data" / "logs" / name
    if not p.exists():
        continue
    hits = [ln.rstrip() for ln in p.read_text(encoding="utf-8", errors="replace").splitlines()
            if pat.search(ln) and not skip.search(ln)]
    print(f"== {name}: {len(hits)} hits (last 25)")
    for ln in hits[-25:]:
        print("  ", ln[:240])
