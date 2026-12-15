"""connor.mcp_client against the fake foo_ai SSE server (and a streamable-HTTP stub)."""
from __future__ import annotations

import asyncio
import json

import pytest
from aiohttp import web

from connor.mcp_client import (MCPClient, MCPNotRunning, MCPProtocolError, MCPTimeout, MCPToolError,
                               SSEParser)

from .conftest import free_port


def test_sse_parser_chunks_crlf_comments_multiline():
    p = SSEParser()
    out = []
    for chunk in [b"event: endpoint\r\nda", b"ta: /message?session_id=1\r\n\r\n", b": keep-alive\n\n",
                  b"data: {\"a\":\ndata: 1}\n", b"\nevent:message\ndata:x\n\n"]:
        out += p.feed(chunk)
    assert out == [("endpoint", "/message?session_id=1"), ("message", '{"a":\n1}'), ("message", "x")]


def test_sse_parser_huge_line():
    p = SSEParser()
    big = "x" * 600_000
    data = f"event: message\ndata: {big}\n\n".encode()
    out = []
    for i in range(0, len(data), 7000):
        out += p.feed(data[i:i + 7000])
    assert out == [("message", big)]


async def test_handshake_call_and_list_tools(foo):
    c = MCPClient(foo.url)
    try:
        res = await c.call_tool("get_volume", {})
        assert json.loads(res.text)["volume_db"] == -10.0
        assert c.connected and c.mode == "sse"
        assert c.server_info == {"name": "foo_ai", "version": "1.0.0"}
        assert foo.methods[:3] == ["initialize", "notifications/initialized", "tools/call"]
        tools = await c.list_tools()
        assert len(tools) == 19 and tools[0]["name"] == "list_library"
    finally:
        await c.close()
    assert not c.connected


async def test_tool_error_and_rpc_error(foo):
    c = MCPClient(foo.url)
    try:
        with pytest.raises(MCPToolError, match="Invalid search query"):
            await c.call_tool("list_library", {"query": "%title% HAS"})
        with pytest.raises(MCPToolError) as ei:
            await c.call_tool("set_active_playlist", {"playlist_guid": "nope"})
        assert ei.value.code == -32602 and "not found" in str(ei.value)
        # the connection survives errors
        assert (await c.call_tool("toggle_mute", {})).text == "Volume muted"
    finally:
        await c.close()


async def test_large_result_over_aiohttp_line_limit(foo):
    from .conftest import T
    foo.state.library = [T(f"file://E:\\m\\Artist {i} - Song {i} with a fairly long title.mp3",
                           f"Artist {i}", f"Song {i} with a fairly long title", "Album") for i in range(3000)]
    c = MCPClient(foo.url)
    try:
        res = await c.call_tool("list_library", {"query": "ALL", "limit": 3000, "offset": 0}, timeout=10)
        assert len(res.text) > 300_000
        assert res.text.startswith("Total tracks: 3000, Returned tracks: 3000")
    finally:
        await c.close()


async def test_timeout_then_next_call_works(foo):
    foo.state.delays["get_volume"] = 0.8
    c = MCPClient(foo.url)
    try:
        with pytest.raises(MCPTimeout):
            await c.call_tool("get_volume", {}, timeout=0.2)
        foo.state.delays.clear()
        assert "Volume" in (await c.call_tool("toggle_mute", {}, timeout=3)).text
        await asyncio.sleep(0.8)               # the late answer to the timed-out call is ignored
        assert c.connected
    finally:
        await c.close()


async def test_dropped_stream_fails_pending_and_reconnects(foo):
    c = MCPClient(foo.url)
    try:
        await c.call_tool("get_volume", {})
        assert foo.gets == 1
        foo.state.delays["get_volume"] = 1.0
        pending = asyncio.create_task(c.call_tool("get_volume", {}, timeout=5))
        await asyncio.sleep(0.1)
        await foo.drop_streams()
        with pytest.raises(MCPNotRunning):
            await pending
        await asyncio.sleep(0.05)
        assert not c.connected
        foo.state.delays.clear()
        res = await c.call_tool("get_volume", {})          # reconnects on the next call
        assert "volume_db" in res.text and foo.gets == 2
    finally:
        await c.close()


async def test_expired_session_is_retried_on_a_new_connection(foo):
    c = MCPClient(foo.url)
    try:
        await c.call_tool("get_volume", {})
        foo.forget_sessions()                  # server restarted its sessions: POST -> 404
        res = await c.call_tool("get_volume", {})
        assert "volume_db" in res.text and foo.gets == 2
    finally:
        await c.close()


async def test_not_running():
    c = MCPClient(f"http://127.0.0.1:{free_port()}/sse", connect_timeout=1)
    with pytest.raises(MCPNotRunning):
        await c.call_tool("get_volume", {})
    assert not c.connected and c.last_error


async def _serve(app: web.Application):
    runner = web.AppRunner(app, shutdown_timeout=0.5)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    return runner, site._server.sockets[0].getsockname()[1]


async def test_not_an_mcp_server():
    async def nothing(request):
        return web.Response(status=404, text="nothing here")

    app = web.Application()
    app.router.add_get("/sse", nothing)
    runner, port = await _serve(app)
    try:
        c = MCPClient(f"http://127.0.0.1:{port}/sse")
        with pytest.raises(MCPProtocolError, match="404"):
            await c.connect()
    finally:
        await runner.cleanup()


async def test_streamable_http_transport():
    seen = {"session": []}

    async def get(request):
        return web.Response(status=405)

    async def post(request):
        msg = await request.json()
        seen["session"].append(request.headers.get("Mcp-Session-Id"))
        if "id" not in msg:
            return web.Response(status=202)
        if msg["method"] == "initialize":
            res = {"protocolVersion": "2025-03-26", "serverInfo": {"name": "stub", "version": "2"}, "capabilities": {}}
            return web.json_response({"jsonrpc": "2.0", "id": msg["id"], "result": res}, headers={"Mcp-Session-Id": "abc"})
        if msg["method"] == "tools/call":
            body = json.dumps({"jsonrpc": "2.0", "id": msg["id"],
                               "result": {"content": [{"type": "text", "text": "hi " + msg["params"]["name"]}]}})
            return web.Response(text=f"event: message\ndata: {body}\n\n", content_type="text/event-stream")
        return web.json_response({"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32601, "message": "no"}})

    app = web.Application()
    app.router.add_get("/mcp", get)
    app.router.add_post("/mcp", post)
    runner, port = await _serve(app)
    try:
        c = MCPClient(f"http://127.0.0.1:{port}/mcp")
        assert (await c.call_tool("ping_tool", {})).text == "hi ping_tool"
        assert c.mode == "http" and c.server_info["name"] == "stub"
        assert seen["session"][0] is None and seen["session"][-1] == "abc"
        await c.close()
    finally:
        await runner.cleanup()
