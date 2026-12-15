"""Dev check: DM-history search speed on the real DB. Prints counts/timings only (no message text)."""
import faulthandler
import sys
from pathlib import Path

faulthandler.dump_traceback_later(25, exit=True)   # never hang silently

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "core"))
from connor.modules.discord.persona import search as S  # noqa: E402

for q in ("minecraft", "steam frame", '"good night"', "pizza OR burger"):
    r = S.search(q, friend="tomfox", limit=10, context=2)
    print(f"{q!r}: total={r['total']} years={len(r['by_year'])} hits={len(r['hits'])} ms={r['ms']}")
a = S.around("tomfox", "2020-06-15", count=40)
print("around:", len(a["messages"]), "messages")
