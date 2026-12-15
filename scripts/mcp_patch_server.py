"""Dev helper: merge fields into one configured MCP server entry through the running core.

    python scripts/mcp_patch_server.py <name> '<json object>' | @<file.json>    e.g. '{"max_tools": 60}'
`env` is merged key by key; other fields replace.
"""
import asyncio
import json
import sys
from pathlib import Path

import aiohttp

ROOT = Path(__file__).resolve().parents[1]


async def main(name: str, patch: dict) -> None:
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
        hit = next((sv for sv in servers if sv["name"] == name), None)
        if hit is None:
            sys.exit(f"no server named {name!r}")
        for k, v in patch.items():
            hit[k] = {**(hit.get(k) or {}), **v} if k == "env" else v
        r = await req("b", "settings.update", {"patch": {"modules": {"mcp_servers": {"servers": servers}}}})
        if "settings" not in r:
            sys.exit(f"rejected: {r}")
        print({k: hit[k] for k in patch})


asyncio.run(main(sys.argv[1], json.loads(Path(sys.argv[2][1:]).read_text(encoding='utf-8-sig') if sys.argv[2].startswith('@') else sys.argv[2])))
