"""Dev check: one line per module from the running core (id, enabled, LED, status text, error)."""
import asyncio
import json
from pathlib import Path

import aiohttp

ROOT = Path(__file__).resolve().parents[1]


async def main() -> None:
    rt = json.loads((ROOT / "data" / "runtime.json").read_text(encoding="utf-8"))
    url = f"ws://127.0.0.1:{rt['port']}/ws?token={rt['token']}&role=devtool"
    async with aiohttp.ClientSession() as s, s.ws_connect(url, max_msg_size=0) as ws:
        await ws.send_json({"type": "modules.list", "id": "m", "data": {}})
        async for msg in ws:
            j = json.loads(msg.data)
            if j.get("type") == "reply" and j.get("id") == "m":
                for m in j["data"]["modules"]:
                    st = m.get("status") or {}
                    print(f"{m['id']:<18} enabled={m.get('enabled')!s:<5} led={st.get('led'):<5} "
                          f"{st.get('text', '')[:50]:<50} {m.get('error') or ''} {m.get('missing') or ''}")
                return


asyncio.run(main())
