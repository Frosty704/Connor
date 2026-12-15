"""The running Connor since its last start: errors, modules, recent persona activity, processes. Read only;
friend names and actions, never message text."""
import os
import sqlite3
import subprocess
import sys
import time

import psutil

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import PY, ROOT  # noqa: E402

lines = (ROOT / "data" / "logs" / "connor.log").read_text(encoding="utf-8", errors="replace").splitlines()
idx = max((i for i, x in enumerate(lines) if "service personas started" in x), default=0)
rest = lines[idx:]
print("last start:", lines[idx][:19] if lines else "?")
errs = [x for x in rest if " ERROR " in x or " CRITICAL " in x or x.startswith("Traceback")]
print("errors since:", len(errs), "(the asyncio _call_connection_lost line at shutdown is a known harmless one)")
for x in errs[:5]:
    print("  ", x[11:170])
r = subprocess.run([str(PY), "-X", "utf8", "scripts/modules_summary.py"], cwd=ROOT, capture_output=True, text=True, timeout=30,
                   encoding="utf-8", errors="replace")
print(r.stdout[:1000] or r.stderr[:300])
cores = [p for p in psutil.process_iter(["name", "cmdline"]) if "python" in (p.info["name"] or "").lower()
         and "-m connor" in " ".join(p.info["cmdline"] or [])]
print("core processes:", len({p.pid for p in cores}))
d = sqlite3.connect(f"file:{ROOT / 'data' / 'connor.sqlite3'}?mode=ro", uri=True)
print("persona, last hour:")
for row in d.execute("select datetime(ts,'unixepoch','localtime'), action, friend from persona_log where ts>? order by ts desc limit 10",
                     (time.time() - 3600,)):
    print("  ", row)
