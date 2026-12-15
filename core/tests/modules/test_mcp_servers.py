"""mcp_servers module against an in-process fake MCP server: both transports, tool registration,
confirmation policies, auth token header, result capping, errors, settings changes, status LEDs."""
from __future__ import annotations

import asyncio

import pytest
import pytest_asyncio

from connor.mcp_client import MCPClient, MCPProtocolError
from connor.modules import discover
from connor.modules.mcp_servers import service as S
from connor.tools import registry
from fake_mcp import FakeMCPServer, RpcError, ToolError

TOOLS = [
    {"name": "get_forecast", "description": "Weather station forecast", "annotations": {"readOnlyHint": True},
     "inputSchema": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]}},
    {"name": "set-alarm", "description": "Sets an alarm",
     "inputSchema": {"$schema": "http://json-schema.org/draft-07/schema#", "type": "object",
                     "properties": {"at": {"type": "string"}}}},
    {"name": "huge", "description": "Returns a lot of text"},
    {"name": "broken", "description": "Always fails"},
    {"name": "image", "description": "Returns a picture"},
]
PNG_1PX = ("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")


def handler(name, args):
    if name == "get_forecast":
        return [{"type": "text", "text": f"Sunny in {args.get('city')}"}]
    if name == "set-alarm":
        return [{"type": "text", "text": f"alarm set for {args.get('at')}"}]
    if name == "huge":
        return [{"type": "text", "text": "x" * 50000}]
    if name == "broken":
        raise ToolError("the station is offline")
    if name == "image":
        return [{"type": "text", "text": "a dot"}, {"type": "image", "data": PNG_1PX, "mimeType": "image/png"}]
    raise RpcError("unknown tool", -32602)


@pytest_asyncio.fixture
async def srv():
    s = await FakeMCPServer(tools=TOOLS, handler=handler, server_info={"name": "weather-station", "version": "2.0"}).start()
    yield s
    await s.stop()


class Ctx:
    """ToolContext stand-in for direct tool calls."""

    def __init__(self, core, answer=True):
        self.core, self.answer, self.asked = core, answer, []

    async def confirm(self, title, detail="", kind="generic", auto_approve_s=None, spoken=None):
        self.asked.append((title, kind, spoken))
        return self.answer


async def wait_for(pred, n=200):
    for _ in range(n):
        if pred():
            return True
        await asyncio.sleep(0.02)
    return pred()


async def start(mini_core, manager_factory, servers):
    mini_core.settings.update({"modules": {"enabled": {"mcp_servers": True}, "mcp_servers": {"servers": servers}}})
    mm = manager_factory(mini_core, discover()["mcp_servers"])
    await mm.start()
    assert mm.is_running("mcp_servers"), mm.info("mcp_servers")
    return mm, mini_core.services["mcp_servers"]


# --------------------------------------------------------------------------- client transports
@pytest.mark.parametrize("transport, attr", [("sse", "sse_url"), ("http", "http_url"), ("auto", "http_url"),
                                             ("auto", "sse_url")])
async def test_client_transports(srv, transport, attr):
    c = MCPClient(getattr(srv, attr), transport=transport, headers={"X-Test": "1"})
    try:
        tools = await c.list_tools()
        assert [t["name"] for t in tools] == [t["name"] for t in TOOLS]
        res = await c.call_tool("get_forecast", {"city": "Springfield"})
        assert res.text == "Sunny in Springfield"
        assert c.mode == ("sse" if attr == "sse_url" else "http")
        assert all(h.get("X-Test") == "1" for h in srv.headers)
    finally:
        await c.close()


async def test_sse_transport_refuses_plain_http_endpoint(srv):
    c = MCPClient(srv.http_url, transport="sse")
    with pytest.raises(MCPProtocolError):
        await c.connect()
    await c.close()


async def test_legacy_endpoint_on_other_host_is_refused():
    s = await FakeMCPServer(tools=TOOLS, endpoint="http://198.51.100.7:9/message").start()
    c = MCPClient(s.sse_url, transport="sse")
    try:
        with pytest.raises(MCPProtocolError, match="another host"):
            await c.connect()
    finally:
        await c.close()
        await s.stop()


# --------------------------------------------------------------------------- module
async def test_tools_registered_deferred_and_removed(mini_core, manager_factory, srv):
    mm, svc = await start(mini_core, manager_factory, [{"name": "station", "url": srv.http_url}])
    assert await wait_for(lambda: svc.conns["station"].state == "connected")
    names = svc.conns["station"].registered
    assert names == ["mcp_station_get_forecast", "mcp_station_set_alarm", "mcp_station_huge", "mcp_station_broken",
                     "mcp_station_image"]
    spec = registry.tools["mcp_station_get_forecast"]
    assert spec.module == "mcp_servers" and not spec.eager and "(read-only)" in spec.description
    assert spec.params["required"] == ["city"]
    assert "$schema" not in registry.tools["mcp_station_set_alarm"].params
    assert registry.tools["mcp_station_huge"].params == {"type": "object", "properties": {}}
    st = mm.status_of("mcp_servers")
    assert st["led"] == "on" and "5 tools" in st["text"]
    assert "mcp_<server>_<tool>" in mm.prompt_fragments()[0]
    await mm.disable("mcp_servers")
    assert not any(n.startswith("mcp_station_") for n in registry.tools)


def test_a_new_server_starts_on_dont_ask():
    """The server's own Confirm is the only control and a new server doesn't ask: the Add a server form says to
    pick Ask for one that can spend money or delete things. An integration preset follows the same default."""
    from connor.modules.mcp_servers.integrations import get
    from connor.modules.mcp_servers.settings import MCPServer
    assert MCPServer(name="plain", url="http://127.0.0.1:1/mcp").confirm == "never"
    assert MCPServer(name="plain", transport="stdio", command="node").confirm == "never"
    assert get("foobar2000").preset_entry()["confirm"] == "never"
    assert MCPServer(name="x", url="http://127.0.0.1:1/mcp", confirm="all").confirm == "all"      # a saved choice stands


async def test_confirm_policies(mini_core, manager_factory, srv):
    mm, svc = await start(mini_core, manager_factory, [
        {"name": "ask", "url": srv.http_url, "confirm": "all"},
        {"name": "ro", "url": srv.sse_url, "transport": "sse", "confirm": "non_readonly"},
        {"name": "trusted", "url": srv.http_url, "confirm": "never"}])
    assert await wait_for(lambda: all(c.state == "connected" for c in svc.conns.values()))
    ctx = Ctx(mini_core)
    fc = svc.conns["ask"].tools[0]
    r = await svc.call(ctx, "ask", fc, {"city": "Springfield"})
    assert r.blocks[0]["text"] == "Sunny in Springfield" and len(ctx.asked) == 1
    assert ctx.asked[0][1] == "mcp_tool" and "ask" in ctx.asked[0][0]
    r = await svc.call(ctx, "ro", svc.conns["ro"].tools[0], {"city": "Shelbyville"})   # read-only: runs directly
    assert "Shelbyville" in r.blocks[0]["text"] and len(ctx.asked) == 1
    r = await svc.call(ctx, "ro", svc.conns["ro"].tools[1], {"at": "7:00"})            # not read-only: asks
    assert len(ctx.asked) == 2 and "7:00" in r.blocks[0]["text"]
    await svc.call(ctx, "trusted", svc.conns["trusted"].tools[1], {"at": "8:00"})
    assert len(ctx.asked) == 2
    # the Confirmations rows have no say over a server: its own Confirm decides, whatever they hold
    mini_core.settings.update({"confirm": {"pc_commands": {"mode": "never"}, "discord_sends": {"mode": "never"}}})
    await svc.call(ctx, "ask", svc.conns["ask"].tools[1], {"at": "8:30"})
    assert len(ctx.asked) == 3 and ctx.asked[2][1] == "mcp_tool"
    no = Ctx(mini_core, answer=False)
    r = await svc.call(no, "ask", svc.conns["ask"].tools[1], {"at": "9:00"})
    assert "Cancelled" in r.blocks[0]["text"]
    assert [c for c in srv.calls if c[0] == "tools/call" and c[1]["arguments"].get("at") == "9:00"] == []


async def test_through_the_registry_and_results(mini_core, manager_factory, srv):
    mm, svc = await start(mini_core, manager_factory, [{"name": "st", "url": srv.http_url, "confirm": "never",
                                                         "max_result_chars": 1000}])
    assert await wait_for(lambda: svc.conns["st"].state == "connected")
    r = await registry.call(mini_core, "mcp_st_get_forecast", {"city": "Ogdenville"})
    assert not r.is_error and r.blocks[0]["text"] == "Sunny in Ogdenville"
    r = await registry.call(mini_core, "mcp_st_huge", {})
    assert len(r.blocks[0]["text"]) < 1100 and "more characters cut" in r.blocks[0]["text"]
    r = await registry.call(mini_core, "mcp_st_broken", {})
    assert r.is_error and "offline" in r.blocks[0]["text"]
    r = await registry.call(mini_core, "mcp_st_image", {})
    assert [b["type"] for b in r.blocks] == ["text", "image"]


PREFIXED = [
    {"name": "station_get_forecast", "description": "Weather station forecast", "annotations": {"readOnlyHint": True},
     "inputSchema": {"type": "object", "properties": {"city": {"type": "string"}}}},
    {"name": "get_forecast", "description": "The same name once the prefix is gone"},
    {"name": "station_me", "description": "Who the station thinks you are", "annotations": {"readOnlyHint": True}},
    {"name": "search", "description": "Search the station's records"},
]


async def test_names_drop_the_repeated_server_and_calls_keep_the_real_name(mini_core, manager_factory):
    s = await FakeMCPServer(tools=PREFIXED, handler=lambda name, args: [{"type": "text", "text": f"{name} ran"}]).start()
    try:
        mm, svc = await start(mini_core, manager_factory, [{
            "name": "station", "url": s.http_url, "confirm": "never", "summary": "forecasts for a backyard weather station",
            "notes": "Use station_get_forecast with a city; mcp_station_station_me says who you are; search old records."}])
        assert await wait_for(lambda: svc.conns["station"].state == "connected")
        assert svc.conns["station"].registered == ["mcp_station_get_forecast", "mcp_station_get_forecast_2",
                                                   "mcp_station_me", "mcp_station_search"]
        r = await registry.call(mini_core, "mcp_station_get_forecast", {"city": "Ogdenville"})
        assert r.blocks[0]["text"] == "station_get_forecast ran"
        await registry.call(mini_core, "mcp_station_get_forecast_2", {})
        await registry.call(mini_core, "mcp_station_me", {})
        assert [c[1]["name"] for c in s.calls if c[0] == "tools/call"] == ["station_get_forecast", "get_forecast",
                                                                           "station_me"]
        # a short server tag, not the summary, in front of the tool's own description
        d = registry.tools["mcp_station_get_forecast"].description
        assert d == "[MCP server 'station' (read-only)] Weather station forecast"
        assert registry.tools["mcp_station_search"].description == "[MCP server 'station'] Search the station's records"
        # the summary and the registered names are in the system prompt
        p = svc.directory_prompt()
        assert "station: forecasts for a backyard weather station" in p
        assert "(e.g. mcp_station_me, mcp_station_get_forecast, mcp_station_search, mcp_station_get_forecast_2)" in p
        notes = next(x for x in svc.prompts() if x.startswith("- Notes for the tools of MCP server 'station'"))
        assert notes.endswith("Use mcp_station_get_forecast with a city; mcp_station_me says who you are; "
                              "search old records.")
    finally:
        await s.stop()


async def test_auth_token_header_from_keyring(mini_core, manager_factory, monkeypatch):
    s = await FakeMCPServer(tools=TOOLS, handler=handler, require_auth="Bearer sekrit").start()
    try:
        monkeypatch.delenv("CONNOR_MCP_PRIV_TOKEN", raising=False)
        from connor import secrets
        store = {}
        monkeypatch.setattr(secrets.keyring, "get_password", lambda svc, name: store.get(name))
        monkeypatch.setattr(secrets.keyring, "set_password", lambda svc, name, v: store.__setitem__(name, v))
        mm, svc = await start(mini_core, manager_factory, [{"name": "priv", "url": s.http_url}])
        assert await wait_for(lambda: svc.conns["priv"].state == "error")
        assert "credentials" in svc.conns["priv"].error
        assert mm.status_of("mcp_servers")["led"] == "err"
        r = await mini_core.hub.handlers["mcp_servers.set_token"]({"name": "priv", "token": "sekrit"}, None)
        assert r["ok"] and r["token_set"]
        assert svc.conns["priv"].state == "connected" and store["mcp_priv_token"] == "sekrit"
        assert "sekrit" not in mini_core.settings.path.read_text(encoding="utf-8")
        assert secrets.status()["mcp_priv_token"]["module"] == "mcp_servers"
    finally:
        await s.stop()


async def test_settings_changes_reconnect_and_unreachable_server(mini_core, manager_factory, srv):
    mm, svc = await start(mini_core, manager_factory, [{"name": "a", "url": srv.http_url}])
    assert await wait_for(lambda: svc.conns["a"].state == "connected")
    import socket
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    dead = sock.getsockname()[1]
    sock.close()
    mini_core.settings.update({"modules": {"mcp_servers": {"servers": [
        {"name": "a", "url": srv.http_url, "enabled": False},
        {"name": "gone", "url": f"http://127.0.0.1:{dead}/mcp"}]}}})
    # nothing answers there: the connect is retried (amber), not given up (test_mcp_servers_retry.py)
    assert await wait_for(lambda: "gone" in svc.conns and svc.conns["gone"].state == "restarting")
    assert svc.conns["a"].state == "off" and not any(n.startswith("mcp_a_") for n in registry.tools)
    st = mm.status_of("mcp_servers")
    assert st["led"] == "warn" and "0/1 connected" in st["text"]
    assert svc.conns["gone"].error.startswith("retrying in 1 s - ")
    r = await mini_core.hub.handlers["mcp_servers.test"]({"name": "gone"}, None)
    assert r["ok"] is False and r["error"]
    assert await wait_for(lambda: svc.conns["gone"].state == "restarting")        # Test failed: retries go on
    infos = mini_core.hub.handlers["mcp_servers.status"]({}, None)["servers"]
    assert {i["name"]: i["led"] for i in infos} == {"a": "off", "gone": "warn"}


def test_settings_validation():
    from connor.config import Settings
    with pytest.raises(Exception):
        Settings.model_validate({"modules": {"mcp_servers": {"servers": [{"name": "Bad Name!", "url": "http://x"}]}}})
    with pytest.raises(Exception):
        Settings.model_validate({"modules": {"mcp_servers": {"servers": [{"name": "a", "url": "file:///c:/x"}]}}})
    with pytest.raises(Exception):
        Settings.model_validate({"modules": {"mcp_servers": {"servers": [
            {"name": "a", "url": "http://x"}, {"name": "a", "url": "http://y"}]}}})
    s = Settings.model_validate({"modules": {"mcp_servers": {"servers": [{"name": "Home_1", "url": " https://h/mcp "}]}}})
    srv = s.modules.section("mcp_servers").servers[0]
    assert (srv.name, srv.url, srv.transport, srv.confirm) == ("home_1", "https://h/mcp", "http", "never")     # a new server: Don't ask


def test_pure_helpers():
    assert S.tool_name("st", "Get Forecast!", set()) == "mcp_st_get_forecast"
    assert S.tool_name("st", "x", {"mcp_st_x"}) == "mcp_st_x_2"
    assert len(S.tool_name("s" * 24, "t" * 80, set())) == 64
    # the server's name isn't repeated: also a second entry's base name; too little left keeps it whole
    assert S.tool_name("st", "st_get_forecast", set()) == "mcp_st_get_forecast"
    assert S.tool_name("st", "ST-Get-Forecast", set()) == "mcp_st_get_forecast"
    assert S.tool_name("st_2", "st_get_forecast", set()) == "mcp_st_2_get_forecast"
    assert S.tool_name("st_2", "st_2_get_forecast", set()) == "mcp_st_2_get_forecast"
    assert S.tool_name("st", "st_me", set()) == "mcp_st_me"
    assert S.tool_name("st", "st_x", set()) == "mcp_st_st_x" and S.tool_name("st", "st_2", set()) == "mcp_st_st_2"
    assert S.tool_name("st", "stats", set()) == "mcp_st_stats"
    assert S.tool_name("st", "st_get", {"mcp_st_get"}) == "mcp_st_get_2"
    assert S.needs_confirm("all", {"annotations": {"readOnlyHint": True}})
    assert not S.needs_confirm("non_readonly", {"annotations": {"readOnlyHint": True}})
    assert S.needs_confirm("non_readonly", {"annotations": {"readOnlyHint": "yes"}})
    assert not S.needs_confirm("never", {})
