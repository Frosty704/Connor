"""The ported modules start and stop cleanly under the real manager (no devices, no network)."""
from __future__ import annotations

import pytest

from connor.modules import discover
from connor.tools import registry


@pytest.mark.parametrize("mid, service, commands", [
    ("live_translation", "live_translation", ["interpreter.start", "interpreter.stop", "interpreter.status"]),
    ("vrchat", "vrchat", ["vrchat.test", "vrchat.status"]),
])
async def test_service_modules_start_and_stop(mini_core, manager_factory, mid, service, commands):
    mm = manager_factory(mini_core, discover()[mid])
    mini_core.settings.update({"modules": {"enabled": {mid: True}}})
    await mm.start()
    assert mm.is_running(mid), mm.info(mid)
    assert mini_core.services[service] is not None
    for c in commands:
        assert c in mini_core.hub.handlers
    assert mm.status_of(mid)["led"] in ("on", "warn", "err", "off")
    await mm.disable(mid)
    assert service not in mini_core.services
    for c in commands:
        assert c not in mini_core.hub.handlers


async def test_tool_modules_own_their_tools(mini_core, manager_factory):
    mods = discover()
    mini_core.settings.update({"modules": {"enabled": {"mcp_servers": True, "song_id": True, "live_translation": True},
                                           "mcp_servers": {"servers": [
        {"name": "foobar2000", "url": "http://127.0.0.1:9/sse", "transport": "sse", "integration": "foobar2000"}]}}})
    mm = manager_factory(mini_core, mods["song_id"], mods["live_translation"], mods["mcp_servers"])
    await mm.start()
    owned = {t.name: t.module for t in registry.tools.values() if t.module}
    assert owned["identify_song"] == "song_id" and owned["start_translation"] == "live_translation"
    assert owned["music_play"] == "mcp_servers"                     # the foobar2000 integration's tool
    assert "music.status" in mini_core.hub.handlers and mini_core.services["music"] is not None
    on = {t.name for t in registry.available(mini_core)}
    assert {"identify_song", "start_translation", "music_play"} <= on
    await mm.disable("song_id")
    assert "identify_song" not in {t.name for t in registry.available(mini_core)}
    frags = "\n".join(mm.prompt_fragments())
    assert "start_translation" in frags and "music_play" in frags
    assert "mcp_<server>_<tool>" not in frags                       # no raw servers configured
    await mm.disable("mcp_servers")
    assert "music_play" not in registry.tools and "music.status" not in mini_core.hub.handlers
    assert "music" not in mini_core.services


def test_card_kinds_have_no_overlap():
    seen = {}
    for m in discover().values():
        for c in m.cards:
            assert c.kind not in seen, f"{c.kind} declared by {seen.get(c.kind)} and {m.id}"
            seen[c.kind] = m.id
