"""Clearing a chat's context, and the safety hand-off: a joke stays a joke, and a reply about
someone's safety is never sent in the owner's name. Fake bridge and model; no real calls."""
from __future__ import annotations

import asyncio
import json
import time

import pytest

from connor.db import db
from connor.modules.discord.common import group_key
from connor.modules.discord.persona import generate, ingest, search, store
from connor.modules.discord.persona.service import SAFETY_HOLD_S, PersonaService
from connor.tools import registry

from persona_helpers import FakeBridge, FakeLLM, FakeVoice, make_package, make_service

JOKE = [("them", "send help the cat locked me in the bathroom lol"),
        ("me", "u ok? if ur actually stuck call someone"),
        ("them", "jk jk im fine, the door was just sticky")]


def reply(messages, safety=None, escalate=False, reason="casual"):
    d = {"messages": messages, "confidence": 0.9, "escalate": escalate, "reason": reason}
    if safety is not None:
        d["safety"] = safety
    return json.dumps(d)


def seen(llm, n=-1) -> str:
    """Everything the model was given for one request: system and user text."""
    kw = llm.messages.calls[n]
    c = kw["messages"][0]["content"]
    user = c if isinstance(c, str) else "\n".join(b.get("text", "") for b in c)
    return "\n".join(b["text"] for b in kw["system"]) + "\n" + user


async def run(svc, key="tomfox"):
    t = svc._tasks.get(key)
    if t is not None:
        await asyncio.gather(t, return_exceptions=True)


@pytest.fixture
async def env(core, tmp_path):
    ingest.import_path(make_package(tmp_path / "me", "csv", "me"), settings=core.settings.s)
    bridge = FakeBridge()
    t0 = time.time() - 3600
    for i, (who, text) in enumerate(JOKE):
        bridge.add("tomfox", who, text, ts=t0 + i * 10)
    core.services["voice"] = FakeVoice()
    llm = FakeLLM(lambda kw: reply(["lol ye"]))
    svc = await make_service(core, bridge, llm)
    yield core, svc, bridge, llm
    await svc.stop()


# ====================================================================== clearing the context
async def test_without_a_cut_the_old_joke_is_still_read(env):
    core, svc, bridge, llm = env
    await bridge.incoming("tomfox", "anyway u on tonight", ts=time.time())
    await run(svc)
    text = seen(llm)
    assert "cat locked me in the bathroom" in text and "anyway u on tonight" in text
    assert "(with tomfox)" in text                       # style examples from this chat's history


async def test_with_a_cut_nothing_from_before_it_is_read(env):
    core, svc, bridge, llm = env
    await svc._recent("tomfox", None)                    # the old lines are stored locally too
    assert any("cat locked" in m["text"] for m in store.recent_for_friend("tomfox", 60))
    r = await svc.clear_context("tomfox")
    assert r["ok"] and r["friend"] == "tomfox"
    await bridge.incoming("tomfox", "anyway u on tonight", ts=time.time() + 1)
    await run(svc)
    text = seen(llm)
    assert "anyway u on tonight" in text
    for old in ("cat locked me", "call someone", "door was just sticky", "(with tomfox)", "nerfed the sniper"):
        assert old not in text, old
    assert bridge.sent == [("tomfox", "lol ye")]
    # stored history and the chat view are untouched, with a marker where the context starts
    assert any("cat locked" in m["text"] for m in store.recent_for_friend("tomfox", 60))
    items, _ = await svc.history_items("tomfox", 50, None)
    kinds = [it["type"] for it in items]
    assert "context_cut" in kinds and kinds.index("context_cut") < len(kinds) - 1
    assert core.of("persona.context")[-1]["friend"] == "tomfox"


async def test_a_message_arriving_after_the_cut_is_answered_even_if_discords_clock_trails(env):
    core, svc, bridge, llm = env
    r = await svc.clear_context("tomfox")
    await bridge.incoming("tomfox", "wait what time is it there", ts=r["since"] - 3)
    await run(svc)
    assert "Newest message from tomfox: wait what time is it there" in seen(llm)
    assert "cat locked me" not in seen(llm)


async def test_older_moments_stop_at_the_cut(env):
    core, svc, bridge, llm = env
    base = time.time() - 7200
    store.insert_messages([("c9", "tomfox", "them", "remember the haunted lighthouse trip", base, "x1", "t"),
                           ("c9", "tomfox", "me", "never going back to that lighthouse", base + 5, "x2", "t")])
    search.ensure_index(background=False)
    incoming = {"text": "that lighthouse again??", "ts": time.time()}
    assert svc._related("tomfox", [], incoming)          # found without a cut
    await svc.clear_context("tomfox")
    assert svc._related("tomfox", [], incoming) == []


async def test_clearing_cancels_the_pending_reply_and_persists(env, core):
    core_, svc, bridge, llm = env
    gate = asyncio.Event()

    async def slow(_s):
        await gate.wait()
    svc._sleep = slow
    await bridge.incoming("tomfox", "yo", ts=time.time())
    await asyncio.sleep(0.05)
    assert svc._stage.get("tomfox") == "delay"
    r = await svc.clear_context("Tomfox")
    assert r["cancelled"] == 1
    await run(svc)
    assert svc._tasks["tomfox"].cancelled() and bridge.sent == []
    again = PersonaService(core)                          # as after a restart
    assert again.context_cut("tomfox") == pytest.approx(r["since"])
    assert store.meta_get("context_cuts")["tomfox"] == pytest.approx(r["since"])


async def test_hub_command_and_tool(env):
    core, svc, bridge, llm = env
    import connor.modules.discord.tools.persona  # noqa: F401  (registers)
    r = await core.hub.handlers["persona.context.clear"]({"friend": "lulu"}, None)
    assert r["ok"] and svc.context_cut("lulu") == r["since"]
    out = await registry.call(core, "persona_clear_context", {"friend": "Lu"})       # an alias
    assert not out.is_error and "lulu" in out.blocks[0]["text"] and svc.context_cut("lulu") >= r["since"]
    bad = await registry.call(core, "persona_clear_context", {"friend": "nobody at all"})
    assert bad.is_error and not svc.context_cut("nobody at all")


# ====================================================================== the safety hand-off
async def test_a_safety_reply_is_held_as_a_draft_and_the_owner_is_alerted(env):
    core, svc, bridge, llm = env
    llm.messages.responder = lambda kw: reply(["hey for real, if ur not safe call 911"], safety=True)
    await bridge.incoming("tomfox", "ok this isnt a joke anymore", ts=time.time())
    await run(svc)
    assert bridge.sent == [] and "auto_sent" not in [r["action"] for r in db.query_sync("SELECT action FROM persona_log")]
    d = core.cards("discord_draft")[-1]
    assert d["friend"] == "tomfox" and d["safety"] is True and "safety" in d["reason"]
    note = core.of("notify")[-1]
    assert note["level"] == "alarm" and note["haptic"] is True and "may need you" in note["title"]
    req = core.of("confirm.request")[-1]
    assert req["kind"] == "discord_safety" and req["auto_approve"] is False
    assert "may be serious" in core.services["voice"].said[-1]
    assert (await svc.list_drafts("pending"))[0]["friend"] == "tomfox"
    assert svc.safety_held("tomfox")


@pytest.mark.parametrize("out", [
    reply(["pls call a crisis line if ur actually hurt"]),                         # the text backstop
    reply(["dude"], escalate=True, reason="friend may be unsafe, needs a person"),   # escalated for safety
])
async def test_the_hand_off_also_reads_the_text_and_a_safety_escalation(env, out):
    core, svc, bridge, llm = env
    llm.messages.responder = lambda kw: out
    await bridge.incoming("tomfox", "hmm", ts=time.time())
    await run(svc)
    assert bridge.sent == [] and core.cards("discord_draft")[-1]["safety"] is True


async def test_the_friends_words_alone_never_hold_a_reply(env):
    # a joke with alarming words, answered casually by the model: sent as usual
    core, svc, bridge, llm = env
    llm.messages.responder = lambda kw: reply(["skill issue tbh"])
    await bridge.incoming("tomfox", "this boss is gonna make me jump off a cliff lmao", ts=time.time())
    await run(svc)
    assert bridge.sent == [("tomfox", "skill issue tbh")] and not svc.safety_held("tomfox")


async def test_ordinary_replies_continue_during_the_hold_but_not_the_topic(env):
    core, svc, bridge, llm = env
    llm.messages.responder = lambda kw: reply(["call 911 if ur in danger"], safety=True)
    await bridge.incoming("tomfox", "ok", ts=time.time())
    await run(svc)
    assert bridge.sent == []
    llm.messages.responder = lambda kw: reply(["lol ok see u in game"])
    await bridge.incoming("tomfox", "anyway u on later", ts=time.time() + 1)
    await run(svc)
    assert bridge.sent == [("tomfox", "lol ok see u in game")]
    assert generate.HOLD_NOTE.format(me="ME") in seen(llm)        # told to leave it alone
    llm.messages.responder = lambda kw: reply(["glad ur safe now"])     # near the topic, not flagged
    await bridge.incoming("tomfox", "k", ts=time.time() + 2)
    await run(svc)
    assert bridge.sent == [("tomfox", "lol ok see u in game")]
    assert "on hold" in core.cards("discord_draft")[-1]["reason"]


async def test_the_hold_expires_and_survives_a_restart(env, core):
    core_, svc, bridge, llm = env
    llm.messages.responder = lambda kw: reply(["are u actually safe rn"], safety=True)
    await bridge.incoming("tomfox", "ok", ts=time.time())
    await run(svc)
    assert PersonaService(core).safety_held("tomfox")             # read back from persona_meta
    svc._clock = lambda: time.time() + SAFETY_HOLD_S + 1
    assert not svc.safety_held("tomfox")
    llm.messages.responder = lambda kw: reply(["glad ur safe now"])
    await bridge.incoming("tomfox", "all good", ts=time.time() + 1)
    await run(svc)
    assert bridge.sent == [("tomfox", "glad ur safe now")]
    assert generate.HOLD_NOTE.format(me="ME") not in seen(llm)


# ====================================================================== groups
CH = "1500000000000000001"
KEY = group_key(CH)


class GroupBridge(FakeBridge):
    def __init__(self):
        super().__init__()
        self.n = 1000
        self.status = {"account": {"display": "Dana", "username": "dana_d"}, "last_error": ""}
        self.last_reply = {}

    def known_groups(self):
        return [{"id": CH, "name": "book club", "configured": True}]

    def msg(self, author, name, text, ts=None):
        self.n += 1
        return {"author": author, "name": name, "text": text, "ts": ts or time.time(), "id": str(self.n),
                "attachments": []}

    async def hear(self, name, text, ts=None):
        m = self.msg("them", name, text, ts)
        self.convs.setdefault(KEY, []).append(m)
        await self.cb(KEY, dict(m))

    async def recent_messages(self, friend, limit=30):
        return [dict(m) for m in self.convs.get(friend, [])][-limit:]

    async def send(self, friend, text, reply_to=None):
        self.sent.append((friend, text))
        self.convs.setdefault(friend, []).append(self.msg("me", "Dana", text))
        return True


@pytest.fixture
async def genv(core):
    core.services["voice"] = FakeVoice()
    core.settings.update({"modules": {"discord": {
        "groups": [{"id": CH, "name": "book club", "mode": "everything"}], "reply_delay_s": [2, 8],
        "group_quiet_s": 5, "group_max_wait_s": 10, "group_min_gap_s": 0}}})
    bridge = GroupBridge()
    llm = FakeLLM(lambda kw: reply(["ha same"]))
    svc = await make_service(core, bridge, llm)
    clock = {"t": time.time()}                     # the group desk's waits jump instead of sleeping

    async def jump(st, s):
        clock["t"] += s
        await asyncio.sleep(0)
    svc.groups._now = lambda: clock["t"]
    svc.groups._wait = jump
    yield core, svc, bridge, llm
    await svc.stop()


async def test_a_group_reply_about_safety_is_handed_off_too(genv):
    core, svc, bridge, llm = genv
    llm.messages.responder = lambda kw: reply(["if anyone is in danger call emergency services"], safety=True)
    await bridge.hear("someone", "lol we are all doomed")
    await run(svc, KEY)
    assert bridge.sent == []
    d = core.cards("discord_draft")[-1]
    assert d["friend"] == KEY and d["safety"] is True
    note = core.of("notify")[-1]
    assert note["level"] == "alarm" and "book club" in note["title"]
    spoken = " ".join(core.services["voice"].said) + " ".join(r["detail"] for r in core.of("confirm.request"))
    assert "book club" in spoken and CH not in spoken and CH not in note["title"] + note["text"]
    assert svc.safety_held(KEY) and "AT MOST" in seen(llm).upper()


async def test_a_group_cut_hides_what_was_said_before(genv):
    core, svc, bridge, llm = genv
    await bridge.hear("someone", "the zombie joke from before", ts=time.time() - 600)
    await run(svc, KEY)
    assert "zombie joke" in seen(llm)
    await svc.clear_context(KEY)
    await bridge.hear("someone", "ok new topic, pizza?", ts=time.time() + 1)
    await run(svc, KEY)
    assert "pizza" in seen(llm) and "zombie joke" not in seen(llm)
    items, _ = svc.groups.history(KEY, 50, None)
    assert [it["type"] for it in items].count("context_cut") == 1 and len(items) >= 3


# ====================================================================== the prompt
def test_auto_and_group_rules_read_jokes_as_jokes_and_drafts_do_not_change():
    auto = generate.build_system("Dana", "a friend", "", "", "", "", "", auto=True)[0]["text"]
    draft = generate.build_system("Dana", "a friend", "", "", "", "", "")[0]["text"]
    grp = generate.build_group_system("Dana", "g", "", "", "", [], "everything")[0]["text"]
    rule = "Read jokes, banter and obvious bits as jokes. Never pile on safety advice: mention help at most once"
    assert rule in auto and rule in grp and rule not in draft
    assert "8. Read jokes" in auto and "9. Read jokes" in grp
    for t in (auto, draft, grp):
        assert '"escalate": false, "safety": false, "reason"' in t and '"safety" = true if the reply' in t


def test_mark_safety_reads_only_the_models_output():
    r = generate.normalize({"messages": ["lol"], "safety": "true"})
    assert generate.mark_safety(r).safety
    r = generate.normalize({"messages": ["haha same"], "reason": "friend joked about being in danger"})
    assert not generate.mark_safety(r).safety                     # not escalated: a reason alone isn't enough
    for why in ("lulu seems hurt by that", "not safe to send without a review", "asks to meet"):
        r = generate.normalize({"messages": ["oh no"], "escalate": True, "reason": why})
        assert not generate.mark_safety(r).safety, why            # ordinary drafts raise no alarm
    assert not generate.raises_safety(["see u at 9", "that movie was a crisis of plot"])
