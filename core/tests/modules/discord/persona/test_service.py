"""Persona policy + draft flow with FakeBridge and a fake Anthropic client."""
from __future__ import annotations

import asyncio
import json
import time

import pytest

from connor.db import db
from connor.modules.discord.persona import ingest
from connor.tools import registry

from persona_helpers import FakeBridge, FakeLLM, FakeVoice, make_package, make_service, reply_json


def auto_confirm(core, answer: bool):
    def lis(t, d):
        if t == "confirm.request":
            asyncio.get_running_loop().call_soon(core.hub.resolve_confirm, d["confirm_id"], answer)
    core.hub.on_event(lis)


async def run(svc, key):
    t = svc._tasks[key]
    await asyncio.gather(t, return_exceptions=True)


def log_actions():
    return [r["action"] for r in db.query_sync("SELECT action FROM persona_log ORDER BY id")]


@pytest.fixture
async def env(core, tmp_path):
    ingest.import_path(make_package(tmp_path / "me", "csv", "me"), settings=core.settings.s)
    ingest.import_path(make_package(tmp_path / "vf", "json", "tomfox"), settings=core.settings.s)
    bridge = FakeBridge()
    bridge.add("tomfox", "them", "yo", ts=1_800_000_000)
    bridge.add("tomfox", "me", "sup", ts=1_800_000_010)
    core.services["voice"] = FakeVoice()
    llm = FakeLLM(lambda kw: reply_json(["lmao not again", "devs hate us fr"], 0.9))
    svc = await make_service(core, bridge, llm)
    yield core, svc, bridge, llm
    await svc.stop()


# ============================================================ auto-send
async def test_auto_reply_friend(env):
    core, svc, bridge, llm = env
    await bridge.incoming("tomfox", "they nerfed the sniper again")
    await run(svc, "tomfox")
    assert bridge.sent == [("tomfox", "lmao not again"), ("tomfox", "devs hate us fr")]
    assert 20 <= svc.sleeps[0] <= 90 and 1.0 <= svc.sleeps[1] <= 7.5      # human delay, then typing gap
    assert core.cards("discord_autoreply")[0]["messages"] == ["lmao not again", "devs hate us fr"]
    assert "auto_sent" in log_actions()
    call = llm.messages.calls[0]
    assert call["model"] == core.settings.s.llm.fast_model
    system = json.dumps(call["system"])
    assert "Example 1" in system and "they nerfed the sniper again" in system      # retrieved pair
    assert "gaming buddy since school" in system                                   # settings notes
    assert "Newest message from tomfox: they nerfed the sniper again" in call["messages"][0]["content"]
    assert core.of("persona.pending") and core.of("persona.sent")


async def test_user_replied_during_delay_aborts(env):
    core, svc, bridge, llm = env

    async def sleep(s):
        bridge.add("tomfox", "me", "lol i got this")
    svc._sleep = sleep
    await bridge.incoming("tomfox", "u there?")
    await run(svc, "tomfox")
    assert bridge.sent == []
    assert log_actions()[-1] == "aborted"


async def test_new_message_during_delay_regenerates(env):
    core, svc, bridge, llm = env
    llm.messages.responder = [reply_json(["first"], 0.9), reply_json(["second"], 0.9)]
    n = {"sleeps": 0}

    async def sleep(s):
        n["sleeps"] += 1
        if n["sleeps"] == 1:
            bridge.add("tomfox", "them", "also what u doing later")
    svc._sleep = sleep
    await bridge.incoming("tomfox", "yo")
    await run(svc, "tomfox")
    assert bridge.sent == [("tomfox", "second")]
    assert len(llm.messages.calls) == 2
    assert "also what u doing later" in llm.messages.calls[1]["messages"][0]["content"]


async def test_pause_during_delay_cancels(env):
    core, svc, bridge, llm = env

    async def sleep(s):
        await svc.pause(30)
        await asyncio.sleep(0)
    svc._sleep = sleep
    await bridge.incoming("tomfox", "yo")
    await run(svc, "tomfox")
    assert bridge.sent == []
    assert svc.paused and (await svc.status())["paused_until"] > time.time()


@pytest.mark.parametrize("reply", [
    reply_json(["prob yeah"], 0.3),
    reply_json(["idk maybe"], 0.95, escalate=True, reason="asks to meet"),
])
async def test_auto_reply_friend_always_gets_a_reply(env, reply):
    # user's rule: auto-reply on = always answer, even when unsure / escalated
    core, svc, bridge, llm = env
    llm.messages.responder = lambda kw: reply
    await bridge.incoming("tomfox", "wanna hop on later")
    await run(svc, "tomfox")
    assert len(bridge.sent) == 1 and not core.cards("discord_draft")
    assert "AUTO-REPLIES SWITCHED ON" in json.dumps(llm.messages.calls[0]["system"]).upper()


async def test_a_friend_without_auto_reply_is_not_answered_and_the_dm_still_shows(env):
    core, svc, bridge, llm = env
    m = await bridge.incoming("lulu", "you around?")
    # no task, no model call, no draft, nothing asked, nothing said, nobody notified
    assert "lulu" not in svc._tasks and llm.messages.calls == [] and not core.cards("discord_draft")
    assert not core.of("confirm.request") and not core.of("notify") and core.services["voice"].said == []
    assert await svc.list_drafts("all") == [] and bridge.sent == []
    assert log_actions() == ["incoming", "skipped"] and core.of("persona.incoming")[-1]["text"] == "you around?"
    row = db.query_sync("SELECT friend, incoming, reason, meta FROM persona_log WHERE action='skipped'")[0]
    assert (row["friend"], row["incoming"], row["reason"], row["meta"]) == ("lulu", "you around?", "auto-reply off", None)
    await bridge.cb("lulu", dict(m))                        # the same message delivered again: logged once
    assert log_actions().count("skipped") == 1
    await bridge.incoming("lulu", "hello??")                # another message gets its own row
    assert log_actions().count("skipped") == 2 and llm.messages.calls == []
    await bridge.incoming("tomfox", "you around?")          # an auto-reply friend isn't affected
    await run(svc, "tomfox")
    assert len(llm.messages.calls) == 1 and len(bridge.sent) == 2


async def test_turning_auto_reply_on_answers_the_friend_from_then_on(env):
    core, svc, bridge, llm = env
    await bridge.incoming("lulu", "you around?")
    assert llm.messages.calls == []
    fr = [{**f.model_dump(), "auto_reply": True} if f.name == "lulu" else f.model_dump() for f in svc.ds.friends]
    core.settings.update({"modules": {"discord": {"friends": fr}}})
    await bridge.incoming("lulu", "now?")
    await run(svc, "lulu")
    assert len(llm.messages.calls) == 1 and bridge.sent[-2][0] == "lulu" and not core.cards("discord_draft")


async def test_bot_question_auto_friend_answered_honestly_non_auto_friend_not_at_all(env):
    core, svc, bridge, llm = env
    llm.messages.responder = lambda kw: reply_json(["lol its connor rn, sam's assistant"], 0.9)
    await bridge.incoming("tomfox", "wait r u a bot")       # auto-reply friend
    await run(svc, "tomfox")
    assert bridge.sent == [("tomfox", "lol its connor rn, sam's assistant")]
    await bridge.incoming("lulu", "wait r u a bot")         # auto-reply off: not answered, not drafted
    assert "lulu" not in svc._tasks and len(llm.messages.calls) == 1 and not core.cards("discord_draft")


async def test_reply_sees_whole_conversation(env):
    core, svc, bridge, llm = env
    for i in range(12):
        bridge.add("tomfox", "them" if i % 2 else "me", f"line {i}")
    await bridge.incoming("tomfox", "so what do u think")
    await run(svc, "tomfox")
    content = llm.messages.calls[0]["messages"][0]["content"]
    assert "line 0" in content and "line 11" in content and "so what do u think" in content


async def test_nothing_but_the_switches_stops_a_reply(env):
    """No quiet hours and no hourly cap: a reply goes out at any hour, after any number in the last hour."""
    core, svc, bridge, llm = env
    for _ in range(50):
        await db.execute("INSERT INTO persona_log(ts, action) VALUES(?, 'auto_sent')", (time.time(),))
    await bridge.incoming("tomfox", "yo")
    await run(svc, "tomfox")
    assert [m for _, m in bridge.sent] == ["lmao not again", "devs hate us fr"] and not core.cards("discord_draft")
    assert not [r for r in db.query_sync("SELECT reason FROM persona_log WHERE action='skipped'")]
    assert not hasattr(svc, "quiet_now") and not hasattr(svc.ds, "quiet_hours") and not hasattr(svc.ds, "max_auto_replies_per_hour")


def test_legacy_consent_note_in_settings_still_loads(tmp_path):
    from connor.config import SettingsStore
    p = tmp_path / "settings.json"
    p.write_text(json.dumps({"modules": {"discord": {"friends": [
        {"name": "tomfox", "auto_reply": True, "consent_note": "agreed 2026-11-02"}]}}}), encoding="utf-8")
    s = SettingsStore(p).s
    assert s.modules.section("discord").friends[0].name == "tomfox" and s.modules.section("discord").friends[0].auto_reply is True
    assert not p.with_suffix(".bad.json").exists()


async def test_disabled_paused_unknown_ignored(env):
    core, svc, bridge, llm = env
    await bridge.incoming("randomguy", "hey")                       # unknown sender
    assert "randomguy" not in svc._tasks and not llm.messages.calls
    await svc.pause()                                               # indefinite
    await bridge.incoming("tomfox", "yo")
    assert "tomfox" not in svc._tasks and log_actions()[-1] == "ignored"
    await svc.resume()
    core.settings.update({"modules": {"discord": {"persona_enabled": False}}})
    await bridge.incoming("tomfox", "yo")
    assert "tomfox" not in svc._tasks and not llm.messages.calls and bridge.sent == []


# ============================================================ drafts
# The only draft that asks is a safety hold (Safe mode): the model's own reply raised someone's safety.
def held(messages=("call 911 if ur in danger",)):
    return json.dumps({"messages": list(messages), "confidence": 0.9, "escalate": False, "reason": "casual",
                       "safety": True})


async def test_a_safety_hold_is_spoken_and_a_yes_sends_it(env):
    core, svc, bridge, llm = env
    llm.messages.responder = lambda kw: held(["it was ok lol", "kinda busy"])
    auto_confirm(core, True)
    await bridge.incoming("tomfox", "how was ur week")
    await run(svc, "tomfox")
    d = core.cards("discord_draft")[0]
    assert d["friend"] == "tomfox" and d["safety"] is True and d["messages"] == ["it was ok lol", "kinda busy"]
    note = core.of("notify")[0]
    assert note["level"] == "alarm" and note["haptic"] is True
    req = core.of("confirm.request")[0]
    assert req["kind"] == "discord_safety" and "tomfox says" in req["detail"] and len(req["detail"]) <= 240
    assert "tomfox says" in core.services["voice"].said[0]          # spoken (no agent service running)
    assert bridge.sent == [("tomfox", "it was ok lol"), ("tomfox", "kinda busy")]
    drafts = await svc.list_drafts("sent")
    assert drafts[0]["note"] == "approved via voice"


async def test_agent_present_speaks_the_safety_question_so_no_double_speech(env):
    core, svc, bridge, llm = env
    llm.messages.responder = lambda kw: held()
    core.services["agent"] = object()
    auto_confirm(core, True)
    await bridge.incoming("tomfox", "yo")
    await run(svc, "tomfox")
    assert core.services["voice"].said == []
    assert bridge.sent


async def test_a_safety_hold_stays_pending_on_a_timeout_and_a_no_skips_it(env):
    core, svc, bridge, llm = env
    llm.messages.responder = lambda kw: held()
    await bridge.incoming("tomfox", "yo")
    await run(svc, "tomfox")                                       # 0.3 s timeout, nobody answers
    pending = await svc.list_drafts("pending")
    assert len(pending) == 1 and bridge.sent == []
    auto_confirm(core, False)
    await bridge.incoming("tomfox", "hello??")
    await run(svc, "tomfox")
    rows = await svc.list_drafts("all")
    assert [r["status"] for r in rows] == ["skipped", "skipped"]
    assert rows[0]["note"] == "declined" and rows[1]["note"] == "superseded by a newer draft"


async def test_the_safety_question_waits_the_one_ask_wait(env):
    """The wait of the spoken "send it?" is the Ask wait of the Confirmations box, not a setting of its own."""
    core, svc, bridge, llm = env
    llm.messages.responder = lambda kw: held()
    assert "draft_confirm_timeout_s" not in type(svc.ds).model_fields
    core.ask_wait_s = 7
    await bridge.incoming("tomfox", "yo")
    for _ in range(50):
        await asyncio.sleep(0.01)
        if core.hub.confirms:
            break
    req = core.of("confirm.request")[0]
    assert req["kind"] == "discord_safety" and req["timeout"] == 7.0
    core.hub.resolve_confirm(next(iter(core.hub.confirms)), False)
    await run(svc, "tomfox")


async def test_newer_message_supersedes_a_hold_waiting_for_confirm(env):
    core, svc, bridge, llm = env
    llm.messages.responder = lambda kw: held()
    core.ask_wait_s = 5
    await bridge.incoming("tomfox", "one")
    for _ in range(20):
        await asyncio.sleep(0.01)
        if core.hub.confirms:
            break
    first = svc._tasks["tomfox"]
    await bridge.incoming("tomfox", "two")
    await asyncio.wait_for(asyncio.gather(first, return_exceptions=True), 2)   # resolved, not left hanging
    rows = await svc.list_drafts("all")
    assert rows[-1]["status"] == "skipped" and "superseded" in rows[-1]["note"]
    core.hub.resolve_confirm(next(iter(core.hub.confirms)), False)
    await run(svc, "tomfox")


async def test_the_old_draft_settings_are_gone_and_nothing_else_asks(env):
    core, svc, bridge, llm = env
    fields = type(svc.ds).model_fields
    assert not {"draft_when_not_auto", "speak_drafts", "auto_min_confidence"} & set(fields)
    await bridge.incoming("tomfox", "yo")                          # an ordinary reply: no question at all
    await run(svc, "tomfox")
    assert bridge.sent and not core.of("confirm.request") and not core.cards("discord_draft")


async def test_commands(env, tmp_path):
    core, svc, bridge, llm = env
    h = core.hub.handlers
    st = await h["persona.status"]({}, None)
    assert st["enabled"] and st["bridge_attached"] and st["messages"]["tomfox"]["me"] == 16
    assert [f["auto_reply"] for f in st["friends"]] == [True, False]

    d = await svc.draft_for("lulu", "say im busy")
    assert "say im busy" in llm.messages.calls[-1]["messages"][0]["content"]
    assert bridge.sent == []
    lst = await h["persona.drafts.list"]({}, None)
    assert lst["drafts"][0]["draft_id"] == d["draft_id"]

    llm.messages.responder = lambda kw: reply_json(["busy rn sorry"], 0.8)
    r = await h["persona.draft.regenerate"]({"draft_id": d["draft_id"], "instruction": "shorter"}, None)
    assert r["messages"] == ["busy rn sorry"] and r["regenerated"]
    assert "shorter" in llm.messages.calls[-1]["messages"][0]["content"]

    sent = await h["persona.draft.approve"]({"draft_id": d["draft_id"], "messages": "busy rn\nttyl"}, None)
    assert sent["status"] == "sent" and "(edited)" in sent["note"]
    assert bridge.sent == [("lulu", "busy rn"), ("lulu", "ttyl")]
    with pytest.raises(ValueError):
        await h["persona.draft.approve"]({"draft_id": d["draft_id"]}, None)       # no double send

    d2 = await svc.draft_for("tomfox")
    assert (await h["persona.draft.skip"]({"draft_id": d2["draft_id"]}, None))["status"] == "skipped"

    p = await h["persona.pause"]({"minutes": 5}, None)
    assert p["paused"] and (await h["persona.resume"]({}, None))["paused"] is False

    await h["persona.profile.set"]({"profile": "# mine", "friend": "tomfox", "notes": "banter"}, None)
    g = await h["persona.profile.get"]({}, None)
    assert g["profile"] == "# mine" and g["friends"]["tomfox"] == "banter"

    f = tmp_path / "extra.txt"
    f.write_text("[2024-05-01 21:33] tomfox: yo\n[2024-05-01 21:34] Dana: sup\n")
    pv = await h["persona.import.preview"]({"path": str(f)}, None)
    assert pv["format"] == "txt_bracketed" and pv["me"] == ["Dana"]
    imp = await h["persona.import"]({"path": str(f)}, None)
    assert imp["inserted"] == 2 and svc._index is None

    logs = await h["persona.log"]({"limit": 100}, None)
    assert {"draft", "draft_sent", "draft_skipped", "paused"} <= {r["action"] for r in logs["log"]}


async def test_send_failure_keeps_draft_pending(env):
    core, svc, bridge, llm = env
    bridge.add("lulu", "them", "heyy")
    d = await svc.draft_for("lulu")
    bridge.fail_send = True
    with pytest.raises(RuntimeError):
        await svc.approve(d["draft_id"])
    assert (await svc._get_draft(d["draft_id"]))["status"] == "pending"


async def test_build_command_emits_progress(env):
    core, svc, bridge, llm = env
    llm.messages.responder = lambda kw: "<profile># Texting persona: Dana\nlowercase</profile>"
    res = await core.hub.handlers["persona.build"]({"wait": True}, None)
    assert res["profile_written"]
    g = await core.hub.handlers["persona.profile.get"]({}, None)
    assert g["edited"] is False
    await core.hub.handlers["persona.profile.set"]({"profile": g["profile"] + "\nmine"}, None)
    assert (await core.hub.handlers["persona.profile.get"]({}, None))["edited"] is True
    await core.hub.handlers["persona.profile.set"]({"profile": g["profile"]}, None)
    stages = [e["stage"] for e in core.of("persona.progress")]
    assert stages[0] == "load" and stages[-1] == "result"
    # the profile now feeds generation
    await svc.draft_for("tomfox")
    assert "lowercase" in json.dumps(llm.messages.calls[-1]["system"])


# ============================================================ agent tools
async def test_agent_tools(env):
    core, svc, bridge, llm = env
    import connor.modules.discord.tools.persona  # noqa: F401  (registers)
    r = await registry.call(core, "discord_draft_reply", {"friend": "tomfox", "instruction": "ask about rank"})
    assert not r.is_error and "not sent" in r.blocks[0]["text"] and bridge.sent == []
    draft_id = (await svc.list_drafts())[0]["draft_id"]

    r = await registry.call(core, "discord_read_dm", {"friend": "tomfox", "limit": 5})
    assert "tomfox: yo" in r.blocks[0]["text"] and "me: sup" in r.blocks[0]["text"]

    r = await registry.call(core, "persona_status", {})
    assert "Persona on" in r.blocks[0]["text"] and "tomfox(auto)" in r.blocks[0]["text"]

    auto_confirm(core, True)
    r = await registry.call(core, "discord_send_draft", {"draft_id": draft_id})
    assert not r.is_error and bridge.sent == [("tomfox", "lmao not again"), ("tomfox", "devs hate us fr")]

    r = await registry.call(core, "persona_pause", {"minutes": 10})
    assert "paused for 10" in r.blocks[0]["text"] and svc.paused
    r = await registry.call(core, "persona_pause", {"resume": True})
    assert not svc.paused

    svc.bridge = None                                       # offline -> imported history
    r = await registry.call(core, "discord_read_dm", {"friend": "tomfox", "limit": 3})
    assert "imported history" in r.blocks[0]["text"]
