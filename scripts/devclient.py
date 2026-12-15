"""Dev/test client for a running core.

    core\\.venv\\Scripts\\python scripts\\devclient.py status.get
    core\\.venv\\Scripts\\python scripts\\devclient.py settings.update "{\\"patch\\": {\\"tts\\": {\\"volume\\": 0.8}}}"
    core\\.venv\\Scripts\\python scripts\\devclient.py chat.send "{\\"text\\": \\"hello\\"}" --listen 20

Reads port/token from data/runtime.json. With --listen N, prints events for N seconds.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

import aiohttp

ROOT = Path(__file__).resolve().parents[1]


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("command")
    ap.add_argument("data", nargs="?", default="{}")
    ap.add_argument("--listen", type=float, default=0.0)
    ap.add_argument("--quiet-logs", action="store_true")
    a = ap.parse_args()
    rt = json.loads((ROOT / "data" / "runtime.json").read_text())
    url = f"ws://127.0.0.1:{rt['port']}/ws?token={rt['token']}&role=devtool"
    async with aiohttp.ClientSession() as s, s.ws_connect(url, max_msg_size=0) as ws:
        await ws.send_json({"type": a.command, "id": "dev1", "data": json.loads(a.data)})
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(a.listen, 30.0)
        got_reply = False
        while loop.time() < deadline:
            try:
                msg = await asyncio.wait_for(ws.receive(), timeout=deadline - loop.time())
            except asyncio.TimeoutError:
                break
            if msg.type != aiohttp.WSMsgType.TEXT:
                break
            m = json.loads(msg.data)
            if m["type"] == "reply" and m.get("id") == "dev1":
                print("REPLY", json.dumps(m.get("data") if "error" not in m else {"error": m["error"]}, indent=2)[:6000])
                got_reply = True
                if not a.listen:
                    break
                deadline = loop.time() + a.listen
            elif a.listen and m["type"] != "hello":
                if a.quiet_logs and m["type"] == "log":
                    continue
                print("EVENT", m["type"], json.dumps(m["data"])[:800])
        return 0 if got_reply else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
