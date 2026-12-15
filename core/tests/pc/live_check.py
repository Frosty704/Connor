"""Manual live smoke check of the PC tools (read-only, except it opens Notepad and
then terminates only the Notepad PID it started). Not collected by pytest.

    core\\.venv\\Scripts\\python.exe core\\tests\\pc\\live_check.py
"""
import asyncio
import os
import sys
import time
from pathlib import Path

os.environ.setdefault("CONNOR_NO_BG_INDEX", "1")
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import psutil  # noqa: E402

from conftest import FakeCtx  # noqa: E402
from connor.tools import load_all, registry  # noqa: E402

load_all()


def txt(r):
    return " | ".join(b.get("text", "[image]") if b["type"] == "text" else "[image]" for b in r.blocks)


async def call(tool_name, **kw):
    ctx = FakeCtx(approve=False)          # any confirm is declined
    r = await registry.tools[tool_name].handler(ctx, **kw)
    print(f"\n### {tool_name}({kw}) error={r.is_error} confirms={len(ctx.confirms)} cards={[c[0] for c in ctx.cards]}")
    print(txt(r)[:1500])
    return r, ctx


async def main():
    await call("search_apps", query="discord")
    await call("list_running_apps")
    await call("list_windows")
    await call("now_playing")
    await call("get_volume")
    await call("find_files", query="readme", max_results=5)
    await call("find_files", query="screenshot", kind="image", max_results=3)
    await call("recent_files", limit=5)
    r, ctx = await call("screenshot_desktop")
    print("image blocks:", [b["type"] for b in r.blocks], "card:", ctx.cards)
    await call("open_app", name="steamvr")

    before = {p.pid for p in psutil.process_iter(["name"]) if (p.info["name"] or "").lower() == "notepad.exe"}
    if before:
        print("\nNotepad already running - skipping the open/close test so the user's Notepad isn't touched.")
        return
    await call("open_app", name="notepad")
    new = set()
    for _ in range(40):
        time.sleep(0.25)
        new = {p.pid for p in psutil.process_iter(["name"]) if (p.info["name"] or "").lower() == "notepad.exe"} - before
        if new:
            break
    print("started notepad PIDs:", new)
    time.sleep(1.0)
    await call("close_app", name="notepad")   # confirm declined -> must stay open
    for pid in new:
        psutil.Process(pid).terminate()
    gone, alive = psutil.wait_procs([psutil.Process(p) for p in new if psutil.pid_exists(p)], timeout=5)
    print("terminated:", [p.pid for p in gone], "alive:", [p.pid for p in alive])


asyncio.run(main())

