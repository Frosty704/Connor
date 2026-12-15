"""Connected-server directory: summaries, keyword matching for per-message hints, the directory
section of the system prompt, and hints reaching only the current message."""
from __future__ import annotations

import sys

from connor.modules import discover
from connor.modules.mcp_servers import directory as D
from connor.tools import registry

from test_mcp_servers_stdio import FAKE, start, wait_for  # noqa: F401


def tool(name, desc, ro=True):
    return {"name": name, "description": desc, "annotations": {"readOnlyHint": ro}}


GAMES = [tool("store_getPlayerCount", "Get the current number of concurrent players for an app."),
         tool("store_getOwnedGames", "Get a player's game library with playtime data."),
         tool("store_setAchievement", "Set an achievement for a player.", ro=False),
         tool("store_getPriceOverview", "Price check for apps in a region.")]
SOCIAL = [tool("chat_friends_list", "List friends (read-only)."),
          tool("chat_status_get", "Get your current status (read-only)."),
          tool("chat_status_set", "Set your status and description.", ro=False),
          tool("chat_me", "Get your profile (read-only).")]


def entries():
    return [D.build_entry("store", "game store data", [(f"mcp_store_{t['name']}", t) for t in GAMES]),
            D.build_entry("chat", "a chat network", [(f"mcp_chat_{t['name']}", t) for t in SOCIAL])]


def names_for(text):
    return [[t["name"] for t in top] for _, top in D.match(text, entries())]


def test_match_picks_the_right_tool():
    assert names_for("what's the player count of that game? check store")[0][0] == "mcp_store_store_getPlayerCount"
    assert names_for("which games do I own")[0] == ["mcp_store_store_getOwnedGames"]
    assert names_for("set my status to busy") == [["mcp_chat_chat_status_set"]]
    assert names_for("who of my friends is online")[0][0] == "mcp_chat_chat_friends_list"


def test_no_false_hints():
    for q in ("what's the weather tomorrow", "open the text editor", "play some music", "remind me in ten minutes"):
        assert D.hint(q, entries()) is None, q


def test_server_name_alone_counts():
    found = D.match("check chat", entries())
    assert found and found[0][0].server == "chat"


def test_basic_summary_and_words():
    assert D.words("getPlayerCount for_the app") == ["player", "count", "app"]
    assert D.basic_summary("x", "Reads weather station data. More text.", []) == "Reads weather station data."
    assert "player" in D.basic_summary("store", "", GAMES)
    assert D.tools_hash(GAMES) == D.tools_hash(list(GAMES)) != D.tools_hash(SOCIAL)


async def test_directory_prompt_hint_and_tagged_descriptions(mini_core, manager_factory, tmp_path):
    srv = {"name": "local", "transport": "stdio", "command": sys.executable, "args": [FAKE],
           "summary": "echo and environment test tools"}
    mm, svc = await start(mini_core, manager_factory, [srv])
    assert await wait_for(lambda: svc.conns["local"].state == "connected")
    p = svc.directory_prompt()
    assert "local: echo and environment test tools" in p and "INSTEAD of web search" in p
    # the summary is in the directory line only: in every description it made the server's tools
    # look alike to tool search; a short server tag stays
    assert registry.tools["mcp_local_echo"].description == "[MCP server 'local' (read-only)] Echo text back"
    h = svc.turn_hint("please echo this text back")
    assert h and "mcp_local_echo" in h
    assert svc.turn_hint("what's the weather") is None
    assert mm.turn_hints("please echo this text back") == [h[:1500]]
    await mm.disable("mcp_servers")


async def test_generated_summary_is_cached(mini_core, manager_factory, monkeypatch):
    calls = []

    async def fake_llm(client, model, server, instructions, tools):
        calls.append(server)
        return "echo and env helpers"
    monkeypatch.setattr(D, "llm_summary", fake_llm)

    class Agent:
        def client(self, model=None):
            return object()
    mini_core.services["agent"] = Agent()
    srv = {"name": "local", "transport": "stdio", "command": sys.executable, "args": [FAKE]}
    mm, svc = await start(mini_core, manager_factory, [srv])
    assert await wait_for(lambda: svc.conns["local"].auto_summary == "echo and env helpers")
    assert "local: echo and env helpers" in svc.directory_prompt()
    await mm.disable("mcp_servers")
    await mm.stop()          # else it sees start() below turn the module on, and runs a second copy that outlives this test
    mm2, svc2 = await start(mini_core, manager_factory, [srv])        # restart: from the cache, no new call
    assert await wait_for(lambda: svc2.conns["local"].state == "connected")
    assert svc2.summary_of(svc2.conns["local"]) == "echo and env helpers" and calls == ["local"]
    await mm2.disable("mcp_servers")


async def test_hint_reaches_the_message_but_not_history():
    from connor.agent.service import AgentService

    class MM:
        def turn_hints(self, text):
            return ["use the local tools"] if "echo" in text else []
    a = AgentService.__new__(AgentService)
    a.core = type("C", (), {"modules": MM()})()
    assert a._turn_hints("echo it") == ["use the local tools"] and a._turn_hints("hi") == []
