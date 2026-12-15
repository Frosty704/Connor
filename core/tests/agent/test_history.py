"""Chat history persistence: cards / tools / errors survive a restart (file URLs rebuilt
with the new port+token), conversations (general / all / discord:<friend>)."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from urllib.parse import quote

import pytest

from connor import db as dbmod
from connor import paths
from connor.agent import history
from connor.agent import service as agent_mod
from connor.config import SettingsStore
from connor.hub import Hub


class Core:
    def __init__(self, tmp: Path, port: int, token: str):
        self.hub = Hub()
        self.hub.bind_loop(asyncio.get_running_loop())
        self.settings = SettingsStore(tmp / "settings.json")
        self.services: dict = {}
        self.port, self.token = port, token

    def file_url(self, p) -> str:
        rel = Path(p).resolve().relative_to(paths.DATA.resolve()).as_posix()
        return f"http://127.0.0.1:{self.port}/files/{quote(rel)}?token={self.token}"


@pytest.fixture
async def env(tmp_path, monkeypatch):
    monkeypatch.setattr(dbmod.db, "path", tmp_path / "t.sqlite3")
    monkeypatch.setattr(dbmod.db, "_conn", None)
    monkeypatch.setattr(paths, "DATA", tmp_path)
    from connor.capture.store import store as capture_store
    monkeypatch.setattr(capture_store, "root", tmp_path / "captures")
    yield tmp_path
    await dbmod.db.stop()


async def boot(tmp, port, token):
    core = Core(tmp, port, token)
    a = agent_mod.AgentService(core)
    await a.start()
    core.services["agent"] = a
    return core, a


def test_stabilize_and_resolve():
    url = "http://127.0.0.1:5111/files/captures/a%20b.png?token=OLD-tok_1"
    s = history.stabilize({"x": [url, "plain"], "n": 3})
    assert s == {"x": ["connor-file:/captures/a%20b.png", "plain"], "n": 3}
    core = type("C", (), {"port": 6222, "token": "NEW"})()
    assert history.resolve(s, core)["x"][0] == "http://127.0.0.1:6222/files/captures/a%20b.png?token=NEW"
    # stale raw URLs from an old session are rewritten too
    assert history.resolve(url, core) == "http://127.0.0.1:6222/files/captures/a%20b.png?token=NEW"


async def test_cards_survive_restart(env):
    from PIL import Image
    from connor.capture.store import store as capture_store
    core, a = await boot(env, 5111, "tokA")
    cap = capture_store.save(Image.new("RGB", (8, 8)), source="desktop")
    await a._log("turn1", "user", "what is this?", {"captures": [cap.id], "source": "ui"})
    await core.hub.emit("chat.tool", {"turn_id": "turn1", "tool_id": "u1", "name": "crypto_price", "status": "running"})
    await core.hub.emit("chat.tool", {"turn_id": "turn1", "tool_id": "u1", "name": "crypto_price",
                                      "status": "done", "summary": "BTC $65k", "ms": 12})
    await core.hub.card("capture", {"capture_id": cap.id, "url": core.file_url(cap.path), "prompt": "what is this?"},
                        turn_id="turn1")
    await core.hub.card("price", {"symbol": "BTC", "price": 65000.0, "spark": [1, 2]}, turn_id="turn1")
    await a._log("turn1", "assistant", "That's a black square. BTC is 65k.", {"model": "m"})
    await core.hub.emit("chat.error", {"turn_id": "turn2", "error": "rate limited"})

    # ---- restart: new process, new port + token, same database
    core2, _ = await boot(env, 6222, "tokB")
    r = await core2.hub.handlers["history.get"]({"conversation": "general", "limit": 50}, None)
    types = [i["type"] for i in r["items"]]
    assert types == ["user", "tool", "card", "card", "assistant", "error"]
    user, tool, capcard, price = r["items"][:4]
    assert user["images"] and ":6222/" in user["images"][0] and "token=tokB" in user["images"][0]
    assert tool["name"] == "crypto_price" and tool["status"] == "done" and tool["summary"] == "BTC $65k"
    assert capcard["kind"] == "capture" and capcard["turn_id"] == "turn1"
    assert capcard["data"]["url"].startswith("http://127.0.0.1:6222/files/captures/") and \
        capcard["data"]["url"].endswith("token=tokB")
    assert price["data"]["symbol"] == "BTC"
    assert r["has_more"] is False
    # stored form never contains a session token
    raw = dbmod.db.query_sync("SELECT meta FROM chat_log WHERE role='card'")
    assert all("tokA" not in x["meta"] for x in raw)

    # paging
    p1 = await core2.hub.handlers["history.get"]({"conversation": "general", "limit": 2}, None)
    assert [i["type"] for i in p1["items"]] == ["assistant", "error"] and p1["has_more"]
    p2 = await core2.hub.handlers["history.get"]({"conversation": "general", "limit": 10,
                                                   "before": p1["next_before"]}, None)
    assert [i["type"] for i in p2["items"]] == ["user", "tool", "card", "card"] and not p2["has_more"]

    # legacy shape still works (Memory tab)
    legacy = await core2.hub.handlers["history.get"]({"limit": 10}, None)
    assert [t["role"] for t in legacy["turns"]] == ["user", "assistant"]


async def test_a_deleted_captures_picture_keeps_its_url_in_the_history(env):
    """The chat shows 'Image deleted' where that URL answers 404; a capture that never existed has no picture."""
    from PIL import Image
    from connor.capture.store import store as capture_store
    core, a = await boot(env, 5111, "tokA")
    cap = capture_store.save(Image.new("RGB", (8, 8)), source="desktop")
    await a._log("turn1", "user", "what is this?", {"captures": [cap.id, "20200101-000000-000"], "source": "ui"})
    h = core.hub.handlers["history.get"]
    r = await h({"conversation": "general", "limit": 10}, None)
    assert [u.split("?")[0].rsplit("/", 1)[1] for u in r["items"][0]["images"]] == [f"{cap.id}.png"]
    capture_store.delete([cap.id])
    r = await h({"conversation": "general", "limit": 10}, None)
    assert [u.split("?")[0].rsplit("/", 1)[1] for u in r["items"][0]["images"]] == [f"{cap.id}.png"]
    assert not cap.path.exists()


async def test_legacy_chat_log_gets_conv_column(env):
    dbmod.db.ensure_schema("CREATE TABLE chat_log(id INTEGER PRIMARY KEY AUTOINCREMENT, turn_id TEXT, role TEXT, "
                           "text TEXT, meta TEXT, ts REAL);")
    dbmod.db.execute_sync("INSERT INTO chat_log(turn_id, role, text, meta, ts) VALUES('t0','user','old one','{}',1.0)")
    core, _ = await boot(env, 1, "x")
    r = await core.hub.handlers["history.get"]({"conversation": "all"}, None)
    assert [(i["type"], i["text"]) for i in r["items"]] == [("user", "old one")]


async def test_discord_last_ts_counts_stored_history(env, monkeypatch):
    """The Discord sub-tab lists DMs with last_ts > 0: stored history counts, a friend with none doesn't."""
    from connor.modules.discord.persona import store
    from connor.modules.discord.persona.service import PersonaService
    core, a = await boot(env, 1, "x")
    core.settings.update({"modules": {"discord": {"persona_enabled": False, "friends": [
        {"name": "imported", "auto_reply": False}, {"name": "Silent", "auto_reply": False},
        {"name": "live", "auto_reply": False}]}}})
    p = PersonaService(core)
    await p.start()
    try:
        store.insert_messages([("ch1", "imported", "them", "old", 500.0, "m1", "import"),
                               ("ch2", "live", "them", "older", 100.0, "m2", "import")])
        await p._log("live", "incoming", "newer", [], None, "", ts=900.0)
        conv = await p.conversation_list()
        assert [(c["friend"], c["last_ts"]) for c in conv] == [("live", 900.0), ("imported", 500.0), ("Silent", 0.0)]
    finally:
        await p.stop()


async def test_discord_conversations(env, monkeypatch):
    from connor.modules.discord.persona.service import PersonaService
    core, a = await boot(env, 1, "x")
    core.settings.update({"general": {"user_name": "Dana"}, "modules": {"discord": {"persona_enabled": False, "friends": [
        {"name": "tomfox", "auto_reply": True}, {"name": "lulu", "auto_reply": False}]}}})
    from connor.modules import register_cards
    unreg = register_cards("discord")           # what the running Discord module registers
    p = PersonaService(core)
    await p.start()
    core.services["persona"] = p
    events = []
    core.hub.on_event(lambda t, d: events.append((t, d)))
    try:
        # older DM history (imported / read live) for context
        from connor.modules.discord.persona import store
        store.insert_messages([("ch1", "tomfox", "them", "old msg", 100.0, "m1", "bridge"),
                               ("ch1", "tomfox", "me", "old reply", 101.0, "m2", "bridge")])
        await a._log("turn1", "user", "send tomfox a meme", {})
        await p._on_incoming("tomfox", {"author": "them", "name": "tomfox", "text": "yo", "ts": 1000.0,
                                          "id": "9", "attachments": [{"url": "https://x/a.gif", "kind": "gif",
                                                                      "name": "dance"}]})
        assert ("persona.incoming", {"friend": "tomfox", "text": "yo", "ts": 1000.0, "id": "9", "attachments": [
            {"url": "https://x/a.gif", "kind": "gif", "name": "dance"}]}) in events
        await p._log("tomfox", "auto_sent", "yo", ["sup", "[GIF: dance]"], 0.9, "", ts=1001.0)
        await p._log("tomfox", "aborted", "yo", ["x"], 0.9, "you replied yourself", ts=1002.0)   # not a DM item
        from connor.modules.discord.persona.generate import Reply
        f = p.find_friend("lulu")
        d = await p.make_draft(f, {"text": "hey", "ts": 1003.0}, Reply(["hii"], 0.8, False, "ok"), "auto-reply is off",
                               ask=False)

        h = core.hub.handlers["history.get"]
        vf = await h({"conversation": "discord:tomfox"}, None)
        assert [(i["type"], i.get("dir"), i.get("earlier", False), i["messages"][0]) for i in vf["items"]] == [
            ("dm", "in", True, "old msg"), ("dm", "out", True, "old reply"),
            ("dm", "in", False, "yo"), ("dm", "out", False, "sup")]
        assert vf["items"][2]["attachments"][0]["kind"] == "gif" and vf["items"][3]["via"] == "auto"
        lu = await h({"conversation": "discord:lulu"}, None)
        assert lu["items"][-1]["type"] == "draft" and lu["items"][-1]["draft"]["draft_id"] == d["draft_id"]
        assert lu["items"][-1]["draft"]["status"] == "pending"

        allv = await h({"conversation": "all"}, None)
        convs = [i["conversation"] for i in allv["items"]]
        assert set(convs) == {"general"}                  # DMs show in the Discord sub-tab only
        assert not any(i.get("earlier") for i in allv["items"])
        # discord cards are stored (tagged) but replayed from persona_log, not duplicated
        assert not any(i["type"] == "card" and i["kind"].startswith("discord") for i in allv["items"])
        assert dbmod.db.query_sync("SELECT conv FROM chat_log WHERE role='card'")[0]["conv"] == "discord:lulu"

        # approving the draft turns it into a sent DM in the history
        p.bridge = type("B", (), {"send": staticmethod(lambda *a: asyncio.sleep(0, True))})()
        await p.approve(d["draft_id"])
        lu = await h({"conversation": "discord:lulu"}, None)
        assert [(i["type"], i.get("via")) for i in lu["items"]][-1] == ("dm", "draft")

        conv = (await core.hub.handlers["history.conversations"]({}, None))["conversations"]
        assert [c["id"] for c in conv] == ["general", "discord:lulu", "discord:tomfox"]
    finally:
        await p.stop()
        for u in unreg:
            u()
