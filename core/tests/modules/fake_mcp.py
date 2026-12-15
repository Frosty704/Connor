"""A small in-process MCP server (aiohttp) for tests: legacy HTTP+SSE and/or streamable HTTP.

    srv = await FakeMCPServer(tools=[{"name": "echo", "inputSchema": {...}}],
                              handler=lambda name, args: [{"type": "text", "text": "hi"}]).start()
    srv.sse_url    # http://127.0.0.1:<port>/sse   (GET stream + POST /message?session_id=...)
    srv.http_url   # http://127.0.0.1:<port>/mcp   (POST JSON-RPC; GET -> 405)

handler(name, args) -> list of content blocks, or raise ToolError (-> isError result) /
RpcError (-> JSON-RPC error). `require_auth` = expected Authorization header value (401 otherwise).
Every request is recorded in `calls` ((method, params)) and `headers`.
"""
from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any, Callable

from aiohttp import web


class ToolError(Exception):
    pass


class RpcError(Exception):
    def __init__(self, msg: str, code: int = -32000):
        super().__init__(msg)
        self.code = code


class FakeMCPServer:
    def __init__(self, tools: list[dict] | None = None, handler: Callable[[str, dict], Any] | None = None,
                 server_info: dict | None = None, require_auth: str | None = None,
                 endpoint: str | None = None) -> None:
        self.tools = list(tools or [])
        self.handler = handler or (lambda name, args: [{"type": "text", "text": f"{name} ok"}])
        self.server_info = server_info or {"name": "fake-mcp", "version": "0.1"}
        self.require_auth = require_auth
        self.endpoint = endpoint                    # legacy: override the endpoint event (tests of origin checks)
        self.sessions: dict[str, asyncio.Queue] = {}
        self.calls: list[tuple[str, dict]] = []
        self.headers: list[dict] = []
        self.gets = 0
        self.runner: web.AppRunner | None = None
        self.port = 0

    @property
    def sse_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/sse"

    @property
    def http_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/mcp"

    async def start(self, port: int = 0) -> "FakeMCPServer":
        app = web.Application()
        app.router.add_get("/sse", self.h_sse)
        app.router.add_post("/message", self.h_message)
        app.router.add_post("/mcp", self.h_http)
        app.router.add_get("/mcp", self.h_http_get)
        self.runner = web.AppRunner(app, shutdown_timeout=0.5)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", port)
        await site.start()
        self.port = site._server.sockets[0].getsockname()[1]
        return self

    async def stop(self) -> None:
        for q in self.sessions.values():
            q.put_nowait(None)
        if self.runner:
            await self.runner.cleanup()
            self.runner = None

    async def drop_streams(self) -> None:
        for q in list(self.sessions.values()):
            q.put_nowait(None)
        await asyncio.sleep(0.05)

    def _authorized(self, request: web.Request) -> bool:
        self.headers.append(dict(request.headers))
        return self.require_auth is None or request.headers.get("Authorization") == self.require_auth

    # ------------------------------------------------------------------ JSON-RPC
    async def answer(self, msg: dict) -> dict | None:
        """The JSON-RPC response for one request (None for notifications)."""
        if "id" not in msg:
            self.calls.append((msg.get("method"), msg.get("params") or {}))
            return None
        mid, method, params = msg["id"], msg.get("method"), msg.get("params") or {}
        self.calls.append((method, params))
        if method == "initialize":
            return {"jsonrpc": "2.0", "id": mid, "result": {
                "protocolVersion": "2024-11-05", "capabilities": {"tools": {}}, "serverInfo": self.server_info}}
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": mid, "result": {"tools": self.tools}}
        if method == "tools/call":
            try:
                r = self.handler(params.get("name"), params.get("arguments") or {})
                if asyncio.iscoroutine(r):
                    r = await r
                return {"jsonrpc": "2.0", "id": mid, "result": {"isError": False, "content": r}}
            except ToolError as e:
                return {"jsonrpc": "2.0", "id": mid, "result": {
                    "isError": True, "content": [{"type": "text", "text": str(e)}]}}
            except RpcError as e:
                return {"jsonrpc": "2.0", "id": mid, "error": {"code": e.code, "message": str(e)}}
        if method == "ping":
            return {"jsonrpc": "2.0", "id": mid, "result": {}}
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "Method not found"}}

    def on_message(self, msg: dict) -> None:
        """Hook: every legacy POSTed message (subclasses record / inspect)."""

    # ------------------------------------------------------------------ legacy HTTP+SSE
    async def h_sse(self, request: web.Request) -> web.StreamResponse:
        if not self._authorized(request):
            return web.Response(status=401, text="unauthorized")
        self.gets += 1
        sid = str(uuid.uuid4())
        q: asyncio.Queue = asyncio.Queue()
        self.sessions[sid] = q
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache"})
        await resp.prepare(request)
        ep = self.endpoint or f"/message?session_id={sid}"
        await resp.write(f"event: endpoint\r\ndata: {ep}\r\n\r\n".encode())
        try:
            while True:
                msg = await q.get()
                if msg is None:
                    break
                await resp.write(f"event: message\ndata: {json.dumps(msg)}\n\n".encode())
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        finally:
            self.sessions.pop(sid, None)
        return resp

    async def h_message(self, request: web.Request) -> web.Response:
        if not self._authorized(request):
            return web.Response(status=401, text="unauthorized")
        q = self.sessions.get(request.query.get("session_id"))
        if q is None:
            return web.Response(status=404, text="Session not found")
        msg = await request.json()
        self.on_message(msg)

        async def go():
            r = await self.answer(msg)
            if r is not None:
                q.put_nowait(r)
        asyncio.get_running_loop().create_task(go())
        return web.Response(status=202, text="Accepted")

    # ------------------------------------------------------------------ streamable HTTP
    async def h_http_get(self, request: web.Request) -> web.Response:
        return web.Response(status=405)                 # no standalone stream: clients POST

    async def h_http(self, request: web.Request) -> web.Response:
        if not self._authorized(request):
            return web.Response(status=401, text="unauthorized")
        msg = await request.json()
        r = await self.answer(msg)
        headers = {"Mcp-Session-Id": "s-1"} if msg.get("method") == "initialize" else {}
        if r is None:
            return web.Response(status=202, headers=headers)
        return web.json_response(r, headers=headers)
