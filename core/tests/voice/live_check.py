"""Manual live check against a running core (reads data/runtime.json).

Holds the mic open for ~1.5 s via ptt.start/ptt.stop and prints voice events."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import aiohttp

ROOT = Path(__file__).resolve().parents[3]


async def main() -> None:
    rt = json.loads((ROOT / "data" / "runtime.json").read_text())
    url = f"ws://127.0.0.1:{rt['port']}/ws?token={rt['token']}&role=devtool"
    async with aiohttp.ClientSession() as s, s.ws_connect(url) as ws:
        n = 0

        async def cmd(t, d=None):
            nonlocal n
            n += 1
            await ws.send_json({"type": t, "id": f"x{n}", "data": d or {}})
            print(">>", t, d or "")

        async def listen(sec):
            loop = asyncio.get_running_loop()
            end = loop.time() + sec
            while loop.time() < end:
                try:
                    m = await asyncio.wait_for(ws.receive_json(), end - loop.time())
                except asyncio.TimeoutError:
                    return
                if m["type"] in ("hello",):
                    continue
                if m["type"] == "log" and not m["data"]["source"].startswith("voice"):
                    continue
                print("  <<", m["type"], json.dumps(m.get("data", m.get("error")))[:300])

        await cmd("ptt.start")
        await listen(1.5)
        await cmd("ptt.stop")
        await listen(3)
        await cmd("settings.update", {"patch": {"hotkeys": {"talk": "ctrl+alt+space"}, "tts": {"volume": 0.3}}})
        await listen(1)
        await cmd("settings.update", {"patch": {"hotkeys": {"talk": "ctrl+shift+space"}, "tts": {"volume": 1.0}}})
        await listen(1)
        await cmd("hotkey.record.start")
        await listen(0.3)
        await cmd("hotkey.record.cancel")
        await listen(0.3)
        await cmd("interpreter.start", {"from_lang": "ja", "to_lang": "en"})
        await listen(1)
        await cmd("interpreter.stop")
        await cmd("voices.preview", {"provider": "azure", "voice_id": "en-US-AvaNeural"})
        await cmd("tts.stop")
        await cmd("ptt.toggle")
        await listen(1.0)
        await cmd("ptt.toggle")
        await listen(3)


if __name__ == "__main__":
    asyncio.run(main())
