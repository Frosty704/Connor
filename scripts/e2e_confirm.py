"""Dev e2e helper: send a chat message and auto-answer confirmation prompts.

    python scripts/e2e_confirm.py "<request text>" --approve-if "tomfox" [--timeout 90]

Approves a confirm.request only if its title+detail contains the --approve-if
substring (case-insensitive); otherwise declines. Prints events as they arrive.
"""
from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path

import aiohttp

ROOT = Path(__file__).resolve().parents[1]


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("text")
    ap.add_argument("--approve-if", default="")
    ap.add_argument("--timeout", type=float, default=90)
    ap.add_argument("--speak", action="store_true")
    a = ap.parse_args()
    rt = json.loads((ROOT / "data" / "runtime.json").read_text())
    url = f"ws://127.0.0.1:{rt['port']}/ws?token={rt['token']}&role=devtool"
    async with aiohttp.ClientSession() as s, s.ws_connect(url, max_msg_size=0) as ws:
        await ws.send_json({"type": "chat.send", "id": "e2e", "data": {"text": a.text, "speak": a.speak}})
        turn = None
        loop = asyncio.get_running_loop()
        end = loop.time() + a.timeout
        while loop.time() < end:
            try:
                msg = await asyncio.wait_for(ws.receive(), end - loop.time())
            except asyncio.TimeoutError:
                break
            if msg.type != aiohttp.WSMsgType.TEXT:
                break
            m = json.loads(msg.data)
            t, d = m.get("type"), m.get("data") or {}
            if t == "reply" and m.get("id") == "e2e":
                turn = d.get("turn_id")
            elif t == "confirm.request":
                blob = f"{d.get('title')}\n{d.get('detail')}"
                ok = bool(a.approve_if) and a.approve_if.lower() in blob.lower()
                print(f"CONFIRM {'APPROVE' if ok else 'DECLINE'}: {blob!r}")
                await ws.send_json({"type": "confirm.respond", "data": {"confirm_id": d["confirm_id"], "approved": ok}})
            elif t == "chat.tool" and d.get("status") != "running":
                print(f"TOOL {d['name']} [{d['status']}] {d.get('summary', '')[:200]}")
            elif t in ("chat.done", "chat.error") and d.get("turn_id") == turn:
                print(t.upper(), d.get("text") or d.get("error"))
                return
        print("TIMEOUT")


asyncio.run(main())
