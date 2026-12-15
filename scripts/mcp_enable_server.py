"""Dev helper: enable/disable one configured MCP server through the running core, then test it.

    python scripts/mcp_enable_server.py <name> [on|off]
"""
import asyncio
import json
import sys
from pathlib import Path

import aiohttp

ROOT = Path(__file__).resolve().parents[1]


async def main(name: str, on: bool) -> None:
    rt = json.loads((ROOT / "data" / "runtime.json").read_text(encoding="utf-8"))
    url = f"ws://127.0.0.1:{rt['port']}/ws?token={rt['token']}"
    async with aiohttp.ClientSession() as s, s.ws_connect(url) as ws:
        n = 0

        async def req(t, data):
            nonlocal n
            n += 1
            mid = f"r{n}"
            await ws.send_json({"type": t, "id": mid, "data": data})
            async for msg in ws:
                j = json.loads(msg.data)
                if j.get("id") == mid and j.get("type") in ("reply", "error", t):
                    return j.get("data") or j
        st = await req("settings.get", {})
        servers = st["settings"]["modules"]["mcp_servers"]["servers"]
        for sv in servers:
            if sv["name"] == name:
                sv["enabled"] = on
        await req("settings.update", {"patch": {"modules": {"mcp_servers": {"servers": servers}}}})
        if on:
            await asyncio.sleep(2)
            r = await req("mcp_servers.test", {"name": name})
            print(json.dumps(r, indent=1, ensure_ascii=False)[:3000])


asyncio.run(main(sys.argv[1], (sys.argv[2] if len(sys.argv) > 2 else "on") == "on"))
