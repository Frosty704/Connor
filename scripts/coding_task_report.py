"""Dev report: the most recent coding_task cards (as persisted) - status, task, the agent's tool
calls, plan, message, error.

    python scripts/coding_task_report.py [N]
"""
import json
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
n = int(sys.argv[1]) if len(sys.argv) > 1 else 3
db = sqlite3.connect(ROOT / "data" / "connor.sqlite3")
rows = db.execute("select ts, turn_id, meta from chat_log where role='card' and text='coding_task' "
                  "order by ts desc limit ?", (n,)).fetchall()
for ts, turn, meta in reversed(rows):
    d = (json.loads(meta or "{}").get("data")) or {}
    print("=" * 100)
    print(time.strftime("%H:%M:%S", time.localtime(ts)), turn, "|", d.get("status"), "|", d.get("project"),
          "|", d.get("agent"), "| model:", d.get("model"), d.get("effort"), "| mode:", d.get("mode"))
    print("stop_reason:", d.get("stop_reason"), "| error:", d.get("error"), "| question:", d.get("question"))
    print("TASK:", (d.get("task") or "")[:1500])
    for t in d.get("turns") or []:
        print("  turn prompt:", (t.get("prompt") or "")[:300])
    for t in d.get("tools") or []:
        print(f"  tool [{t.get('status')}] {t.get('kind')}: {t.get('title')}" + ("  (auto)" if t.get("auto") else ""))
    for p in d.get("plan") or []:
        print(f"  plan [{p.get('status')}] {p.get('content')}")
    print("FILES:", d.get("files"))
    print("THOUGHTS:", (d.get("thoughts") or "")[-1500:])
    print("MESSAGE:", (d.get("message") or "")[-3000:])
