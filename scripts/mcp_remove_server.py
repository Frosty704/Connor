"""Dev helper: remove one configured MCP server entry through the running core.

    python scripts/mcp_remove_server.py <name>
"""
import asyncio
import json
import sys
from pathlib import Path

import aiohttp

ROOT = Path(__file__).resolve().parents[1]


async def main(name: str) -> None:
    rt = json.loads((ROOT / "data" / "runtime.json").read_text(encoding="utf-8"))
    url = f"ws://127.0.0.1:{rt['port']}/ws?token={rt['token']}&role=devtool"
    async with aiohttp.ClientSession() as s, s.ws_connect(url, max_msg_size=0) as ws:
        async def req(mid, t, data):
            await ws.send_json({"type": t, "id": mid, "data": data})
            async for msg in ws:
                j = json.loads(msg.data)
                if j.get("type") == "reply" and j.get("id") == mid:
                    return j.get("data") or {}
        st = await req("a", "settings.get", {})
        servers = st["settings"]["modules"]["mcp_servers"]["servers"]
        kept = [sv for sv in servers if sv["name"] != name]
        await req("b", "settings.update", {"patch": {"modules": {"mcp_servers": {"servers": kept}}}})
        print("servers now:", [sv["name"] for sv in kept])


asyncio.run(main(sys.argv[1]))
