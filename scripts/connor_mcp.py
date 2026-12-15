"""Connor as an MCP server for Hermes: a small stdio shim that Hermes starts.

Hermes speaks MCP to this program; this program finds the running Connor through data/runtime.json
(its port and token change on every launch) and passes each call to the hub as a command of the
Hermes module (see core/connor/modules/hermes/bridge.py). It holds no secrets and stays up when
Connor is down, so a call then gets a plain answer instead of a dead server.

CONNOR_MCP_ORIGIN=connor_task is set for sessions Connor itself started: connor_ask is refused
there, so a request can't go round in a loop.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import uuid
from pathlib import Path

RUNTIME = Path(os.environ.get("CONNOR_MCP_RUNTIME") or Path(__file__).resolve().parents[1] / "data" / "runtime.json")
ORIGIN = os.environ.get("CONNOR_MCP_ORIGIN", "external")
PROTOCOL = "2025-03-26"
HUB_TIMEOUT_S = 115.0
NOT_RUNNING = "Connor isn't running."
MODULE_OFF = "The Hermes module is off in Connor."

TOOLS = [
    {"name": "connor_status", "description": "Is the user's voice assistant Connor free or busy, is the user in VR, what's playing.",
     "inputSchema": {"type": "object", "properties": {}}, "annotations": {"readOnlyHint": True}},
    {"name": "connor_notify", "description": "Show the user a short notice through Connor, optionally read aloud.",
     "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}, "speak": {"type": "boolean"}},
                     "required": ["text"]}},
    {"name": "connor_reminder", "description": "Set a reminder in Connor; the user confirms first. `when` is like 'in 20 minutes' or 'tomorrow 9am'.",
     "inputSchema": {"type": "object", "properties": {"when": {"type": "string"}, "text": {"type": "string"}},
                     "required": ["when", "text"]}},
    {"name": "connor_tool", "description": "Call one of the few Connor tools the user allowed. An unknown name returns the list.",
     "inputSchema": {"type": "object", "properties": {"name": {"type": "string"}, "args": {"type": "object"}},
                     "required": ["name"]}},
    {"name": "connor_ask", "description": "Ask Connor to handle something as a full turn; the user confirms first. Refused while Connor is busy. Prefer the other tools.",
     "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}},
]
COMMANDS = {"connor_status": "hermes.connor_status", "connor_notify": "hermes.notify", "connor_reminder": "hermes.reminder",
            "connor_tool": "hermes.tool", "connor_ask": "hermes.ask_connor"}


def runtime() -> dict | None:
    try:
        d = json.loads(RUNTIME.read_text(encoding="utf-8"))
        return d if d.get("port") and d.get("token") else None
    except (OSError, ValueError):
        return None


async def hub_call(command: str, data: dict) -> str:
    """One hub command -> the text Hermes sees."""
    rt = runtime()
    if rt is None:
        return NOT_RUNNING
    import aiohttp
    url = f"http://127.0.0.1:{int(rt['port'])}/ws"
    rid = uuid.uuid4().hex
    try:
        async with aiohttp.ClientSession() as http:
            async with http.ws_connect(url, params={"token": rt["token"], "role": "devtool"}, heartbeat=20,
                                       max_msg_size=64 * 1024 * 1024) as ws:
                await ws.send_json({"type": command, "id": rid, "data": data})
                async with asyncio.timeout(HUB_TIMEOUT_S):
                    async for msg in ws:
                        if msg.type != aiohttp.WSMsgType.TEXT:
                            continue
                        m = json.loads(msg.data)
                        if m.get("type") == "reply" and m.get("id") == rid:
                            if m.get("error"):
                                return MODULE_OFF if "unknown command" in str(m["error"]) else "Connor couldn't do that."
                            return describe(m.get("data"))
    except TimeoutError:
        return "Connor took too long to answer."
    except (aiohttp.ClientError, OSError, ValueError):
        return NOT_RUNNING
    return NOT_RUNNING


def describe(d) -> str:
    if not isinstance(d, dict):
        return "Done."
    if d.get("message") is not None:
        return str(d["message"]) or "Done."
    return json.dumps({k: v for k, v in d.items() if k != "ok"}, ensure_ascii=False)


async def call_tool(name: str, args: dict) -> dict:
    command = COMMANDS.get(name)
    if command is None:
        return {"content": [{"type": "text", "text": f"Unknown tool: {name}"}], "isError": True}
    data = dict(args or {})
    if name == "connor_ask":
        data["origin"] = ORIGIN
    return {"content": [{"type": "text", "text": await hub_call(command, data)}]}


async def handle(msg: dict) -> dict | None:
    method, rid = msg.get("method"), msg.get("id")
    if rid is None:
        return None                                      # a notification
    if method == "initialize":
        result = {"protocolVersion": PROTOCOL, "capabilities": {"tools": {}},
                  "serverInfo": {"name": "connor", "version": "1.0"}}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        p = msg.get("params") or {}
        result = await call_tool(str(p.get("name")), p.get("arguments") or {})
    elif method == "ping":
        result = {}
    else:
        return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "Method not found"}}
    return {"jsonrpc": "2.0", "id": rid, "result": result}


async def main() -> None:
    loop = asyncio.get_running_loop()
    lock = asyncio.Lock()
    tasks: set[asyncio.Task] = set()

    async def answer(msg: dict) -> None:
        reply = await handle(msg)
        if reply is not None:
            async with lock:
                sys.stdout.write(json.dumps(reply, ensure_ascii=True) + "\n")
                sys.stdout.flush()

    while True:
        line = await loop.run_in_executor(None, sys.stdin.readline)
        if not line:
            break
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if isinstance(msg, dict):
            t = loop.create_task(answer(msg))            # a slow connor_ask doesn't hold up the others
            tasks.add(t)
            t.add_done_callback(tasks.discard)
    for t in tasks:
        t.cancel()


if __name__ == "__main__":
    asyncio.run(main())
    os._exit(0)                                          # the stdin reader thread would hold exit up
