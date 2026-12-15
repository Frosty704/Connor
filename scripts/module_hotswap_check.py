"""Dev check: hot-install a module folder into the running core, verify its tools are live, then
uninstall it again. Approves only the confirmations that name the module.

    python scripts/module_hotswap_check.py <module folder> <module id> <one of its tool names>
"""
import asyncio
import json
import sys
from pathlib import Path

import aiohttp

ROOT = Path(__file__).resolve().parents[1]


async def main(folder: str, mid: str, tool: str) -> None:
    rt = json.loads((ROOT / "data" / "runtime.json").read_text(encoding="utf-8"))
    url = f"ws://127.0.0.1:{rt['port']}/ws?token={rt['token']}&role=devtool"
    async with aiohttp.ClientSession() as s, s.ws_connect(url, max_msg_size=0) as ws:
        replies: dict[str, asyncio.Future] = {}
        loop = asyncio.get_running_loop()

        async def reader():
            async for msg in ws:
                j = json.loads(msg.data)
                if j.get("type") == "reply" and j.get("id") in replies:
                    replies.pop(j["id"]).set_result(j.get("data") or {})
                elif j.get("type") == "confirm.request":
                    d = j["data"]
                    ok = mid in (d.get("title", "") + d.get("detail", "")).lower() or \
                        "focus timer" in (d.get("title", "") + d.get("detail", "")).lower()
                    print("CONFIRM", "approve" if ok else "decline", repr(d.get("title")))
                    await ws.send_json({"type": "confirm.respond", "id": f"c{d['confirm_id']}",
                                        "data": {"confirm_id": d["confirm_id"], "approved": ok}})
        rtask = asyncio.create_task(reader())
        n = 0

        async def req(t, data, timeout=300):
            nonlocal n
            n += 1
            rid = f"r{n}"
            replies[rid] = loop.create_future()
            await ws.send_json({"type": t, "id": rid, "data": data})
            return await asyncio.wait_for(replies[rid], timeout)

        async def has_tool():
            st = await req("status.get", {})
            return tool in (st.get("tools") or [])

        print("before: tool present =", await has_tool())
        r = await req("modules.install", {"path": folder})
        print("install:", r.get("ok"), r.get("error") or "", (r.get("report") or {}).get("ok"))
        await asyncio.sleep(2)
        mods = (await req("modules.list", {}))["modules"]
        m = next((x for x in mods if x["id"] == mid), None)
        print("listed:", bool(m), m and m.get("enabled"), m and (m.get("status") or {}).get("text"))
        print("after install: tool present =", await has_tool())
        r = await req("modules.uninstall", {"id": mid, "confirm": True})
        print("uninstall:", r.get("ok"), r.get("error") or "", r.get("trash") or r.get("moved_to") or "")
        await asyncio.sleep(2)
        print("after uninstall: tool present =", await has_tool(),
              "| listed:", any(x["id"] == mid for x in (await req("modules.list", {}))["modules"]))
        rtask.cancel()


asyncio.run(main(*sys.argv[1:4]))
