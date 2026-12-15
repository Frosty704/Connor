"""discord.send_text: the Discord sub-tab's message box. The user's words go straight through the
bridge, with no model and no confirmation, and count as the user replying. Fake bridge only."""
from __future__ import annotations

import asyncio
import json
import time

import pytest

from connor.db import db
from connor.modules.discord.persona import store

from persona_helpers import FakeBridge, FakeLLM, FakeVoice, make_service, reply_json


class Bridge(FakeBridge):
    """What send_text needs from the real bridge."""

    def __init__(self):
        super().__init__()
        self.state = "ready"
        self.last_send_status = "confirmed"
        self.status = {"last_error": ""}
        self.gate: asyncio.Event | None = None
        self.calls: list[tuple[str, str]] = []
        self.prefixes: dict[str, str] = {}

    async def ensure_ready(self, start=None, timeout=45):
        return self.state

    def not_ready_text(self, st):
        return f"Background Discord is {st} - nothing was sent."

    async def send(self, friend, text):
        self.calls.append((friend, text))
        if self.gate:
            await self.gate.wait()
        if self.fail_send:
            self.status["last_error"] = "lost the DM before sending"
            return False
        p = self.prefixes.get(friend)
        return await super().send(friend, f"{p} {text}" if p else text)


class Voice(FakeVoice):
    def __init__(self):
        super().__init__()
        self.earcons: list[str] = []

    def play_earcon(self, kind):
        self.earcons.append(kind)


@pytest.fixture
async def env(core):
    core.services["voice"] = Voice()
    bridge = Bridge()
    llm = FakeLLM(lambda kw: reply_json(["on my way"], 0.9))
    svc = await make_service(core, bridge, llm)
    yield core, svc, bridge, llm
    await svc.stop()


def cmd(core, **data):
    return core.hub.handlers["discord.send_text"](data, None)


def rows(action=None):
    sql = "SELECT action, messages FROM persona_log" + (" WHERE action=?" if action else "") + " ORDER BY id"
    return db.query_sync(sql, (action,) if action else ())


async def run(svc, key):
    await asyncio.gather(svc._tasks[key], return_exceptions=True)


async def test_sends_the_exact_text_with_no_model_and_no_confirm(env):
    core, svc, bridge, llm = env
    r = await cmd(core, friend="tomfox", text="be there at 8, Bring the Cards!")
    assert r["ok"] is True and r["error"] == "" and r["status"] == "confirmed"
    assert bridge.sent == [("tomfox", "be there at 8, Bring the Cards!")]
    assert llm.messages.calls == [] and not core.of("confirm.request")
    assert [json.loads(x["messages"]) for x in rows("owner_sent")] == [["be there at 8, Bring the Cards!"]]
    ev = core.of("persona.sent")[-1]
    assert ev["via"] == "typed" and ev["auto"] is False and ev["messages"] == ["be there at 8, Bring the Cards!"]
    assert core.services["voice"].earcons == []


async def test_line_breaks_go_out_flattened_and_are_stored_that_way(env):
    core, svc, bridge, llm = env
    await cmd(core, friend="tomfox", text="first line\nsecond line\n")
    assert bridge.sent == [("tomfox", "first line second line")]          # what the client would type
    assert json.loads(rows("owner_sent")[0]["messages"]) == ["first line second line"]


async def test_an_alias_goes_to_the_friend(env):
    core, svc, bridge, llm = env
    await cmd(core, friend="Lu", text="hi")
    assert bridge.sent == [("lulu", "hi")]


async def test_send_enabled_off(env):
    core, svc, bridge, llm = env
    core.settings.update({"modules": {"discord": {"send_enabled": False}}})
    r = await cmd(core, friend="tomfox", text="hi")
    assert r["ok"] is False and "turned off" in r["error"]
    assert bridge.calls == [] and rows("owner_sent") == []
    assert core.services["voice"].earcons == ["error"]


@pytest.mark.parametrize("state", ["off", "not_logged_in", "visible", "starting"])
async def test_bridge_not_ready(env, state):
    core, svc, bridge, llm = env
    bridge.state = state
    r = await cmd(core, friend="tomfox", text="hi")
    assert r == {"ok": False, "error": f"Background Discord is {state} - nothing was sent."}
    assert bridge.calls == [] and rows("owner_sent") == [] and not core.of("persona.sent")
    assert core.services["voice"].earcons == ["error"]


async def test_no_bridge(core):
    core.services["voice"] = Voice()
    svc = await make_service(core)
    try:
        r = await cmd(core, friend="tomfox", text="hi")
        assert r["ok"] is False and "isn't available" in r["error"]
    finally:
        await svc.stop()


async def test_failed_send_reports_why(env):
    core, svc, bridge, llm = env
    bridge.fail_send = True
    r = await cmd(core, friend="tomfox", text="hi")
    assert r["ok"] is False and "lost the DM before sending" in r["error"]
    assert rows("owner_sent") == [] and not core.of("persona.sent")
    assert core.services["voice"].earcons == ["error"]


async def test_unconfirmed_counts_as_sent_and_says_not_to_resend(env):
    core, svc, bridge, llm = env
    bridge.last_send_status = "unconfirmed"
    r = await cmd(core, friend="tomfox", text="hi")
    assert r["ok"] is True and r["status"] == "unconfirmed" and "Don't resend" in r["note"]
    assert len(rows("owner_sent")) == 1


async def test_double_press_sends_once(env):
    core, svc, bridge, llm = env
    bridge.gate = asyncio.Event()
    first = asyncio.create_task(cmd(core, friend="tomfox", text="hi"))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    second = await asyncio.wait_for(cmd(core, friend="tomfox", text="hi"), 2)
    assert second["ok"] is False and "Still sending" in second["error"]
    bridge.gate.set()
    assert (await first)["ok"] is True
    assert bridge.calls == [("tomfox", "hi")] and len(rows("owner_sent")) == 1
    assert core.services["voice"].earcons == []                  # a guard, not a failure
    assert (await cmd(core, friend="tomfox", text="hi again"))["ok"] is True   # free again afterwards


async def test_empty_and_channel_are_refused(env):
    core, svc, bridge, llm = env
    assert (await cmd(core, friend="tomfox", text="   \n"))["ok"] is False
    assert (await cmd(core, friend="", text="hi"))["ok"] is False
    assert (await cmd(core, friend="#general", text="hi"))["ok"] is False
    assert bridge.calls == []


async def test_pending_auto_reply_stands_down(env):
    """As when the user replies by hand: their message shows up in the DM, and isn't Connor's."""
    core, svc, bridge, llm = env

    async def sleep(s):
        await cmd(core, friend="tomfox", text="on it")
    svc._sleep = sleep
    await bridge.incoming("tomfox", "u there?")
    await run(svc, "tomfox")
    assert bridge.sent == [("tomfox", "on it")]                  # the reply never went
    aborted = db.query_sync("SELECT reason FROM persona_log WHERE action='aborted'")
    assert [r["reason"] for r in aborted] == ["you replied yourself"]
    assert not svc._connor_sent.get("tomfox")


async def test_stands_down_without_reading_it_back(env):
    """The DM can't be read just then, or the text matches something Connor said lately."""
    core, svc, bridge, llm = env

    async def blind(friend, limit=30):
        return []
    bridge.recent_messages = blind
    svc._connor_sent["tomfox"] = [(time.time(), "on it")]

    async def sleep(s):
        await cmd(core, friend="tomfox", text="on it")
    svc._sleep = sleep
    await bridge.incoming("tomfox", "u there?")
    await run(svc, "tomfox")
    assert bridge.sent == [("tomfox", "on it")]
    assert [r["action"] for r in rows()][-1] == "aborted"


async def test_failed_send_leaves_the_auto_reply_to_go(env):
    core, svc, bridge, llm = env

    async def sleep(s):
        bridge.fail_send = True
        await cmd(core, friend="tomfox", text="on it")
        bridge.fail_send = False
    svc._sleep = sleep
    await bridge.incoming("tomfox", "u there?")
    await run(svc, "tomfox")
    assert bridge.sent == [("tomfox", "on my way")]


async def test_message_before_the_friend_writes_does_not_stop_the_reply(env):
    core, svc, bridge, llm = env
    await cmd(core, friend="tomfox", text="hey")
    await asyncio.sleep(0.01)
    await bridge.incoming("tomfox", "hey u")
    await run(svc, "tomfox")
    assert bridge.sent == [("tomfox", "hey"), ("tomfox", "on my way")]


async def test_a_send_in_progress_is_waited_for(env):
    """The delay ends while the user's message is going out: wait to see how that ends."""
    core, svc, bridge, llm = env
    bridge.gate = asyncio.Event()
    box: list[asyncio.Task] = []

    async def sleep(s):
        box.append(asyncio.create_task(cmd(core, friend="tomfox", text="on it")))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        asyncio.get_running_loop().call_later(0.5, bridge.gate.set)     # long after the read-back
    svc._sleep = sleep
    await bridge.incoming("tomfox", "u there?")
    await run(svc, "tomfox")
    await box[0]
    assert bridge.calls == [("tomfox", "on it")]
    assert len(db.query_sync("SELECT id FROM persona_log WHERE action='auto_sent'")) == 0


async def test_a_typed_message_doesnt_stop_the_next_auto_reply(env):
    core, svc, bridge, llm = env
    for i in range(3):
        assert (await cmd(core, friend="tomfox", text=f"msg {i}"))["ok"] is True
    from connor.modules.discord.persona import generate
    ok, why = await svc.auto_allowed(svc.find_friend("tomfox"), generate.Reply(["x"], 0.9, False, "x"))
    assert ok, why


async def test_replays_from_history_once_with_its_tag(env):
    core, svc, bridge, llm = env
    await cmd(core, friend="tomfox", text="see you there")
    items, more = await svc.history_items("tomfox", 60, None, earlier=True)
    assert [(i["dir"], i["via"], i["messages"]) for i in items] == [("out", "typed", ["see you there"])]
    conv = await svc.conversation_list()
    assert next(c for c in conv if c["friend"] == "tomfox")["last_ts"] > 0


async def test_read_back_is_the_users_own_words_and_not_logged_twice(env):
    """The next read of the DM stores it once, as the user's, without the DM's prefix. The DM's
    replay shows the logged message only, not its stored copy as well."""
    core, svc, bridge, llm = env
    core.settings.update({"modules": {"discord": {"friends": [
        {"name": "tomfox", "auto_reply": True, "prefix": "[connor]"}]}}})
    bridge.prefixes["tomfox"] = "[connor]"
    await cmd(core, friend="tomfox", text="see you there")
    assert bridge.sent == [("tomfox", "[connor] see you there")]
    await svc._recent("tomfox", None)
    await svc._recent("tomfox", None)
    stored = db.query_sync("SELECT author, text FROM persona_messages")
    assert [(r["author"], r["text"]) for r in stored] == [("me", "see you there")]
    assert len(rows("owner_sent")) == 1 and not rows("incoming")
    assert not svc._connor_sent.get("tomfox")
    db.execute_sync("UPDATE persona_messages SET ts = (SELECT ts FROM persona_log WHERE action='owner_sent') - 5")
    items, _ = await svc.history_items("tomfox", 60, None, earlier=True)
    assert len(items) == 1 and items[0]["via"] == "typed"
    assert store.last_message_ts("tomfox") > 0
