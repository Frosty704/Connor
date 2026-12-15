"""settings modules.discord.persona_safety: Safe mode (the default) keeps the safety hand-off, its
holds and the safety prompt lines; Unfiltered drops all of them. Fake bridge and model; no real calls."""
from __future__ import annotations

import time

import pytest

from connor.modules.discord.persona import generate, store
from connor.modules.discord.persona.service import PersonaService

from persona_helpers import FakeLLM, make_service
from test_context_safety import KEY, env, genv, reply, run, seen  # noqa: F401  (fixtures)

CRISIS_REPLY = "ok call a crisis line after that match"
BANTER = ("Dark humour, death jokes and over-the-top bits are normal banter {among}: read jokes as jokes and "
          "answer them the way Dana would. Never bring up crisis lines, emergency numbers, safety check-ins or "
          "mental-health advice, and never go back to an earlier topic when the latest message has moved on.")
REMOVED = ('"safety"', "safety advice", "mention help", "Read jokes, banter and obvious bits")
NAMED = ("988", "911", "999", "112", "hotline", "lifeline", "samaritans")


def unfiltered(core):
    core.settings.update({"modules": {"discord": {"persona_safety": "unfiltered"}}})


def safe(core):
    core.settings.update({"modules": {"discord": {"persona_safety": "safe"}}})


def actions():
    from connor.db import db
    return [r["action"] for r in db.query_sync("SELECT action FROM persona_log")]


# ====================================================================== the setting
def test_safe_is_the_default(core):
    from connor.modules.discord.settings import section
    assert section(core.settings.s).persona_safety == "safe"
    assert not PersonaService(core).unfiltered


async def test_safe_mode_still_hands_a_crisis_line_reply_off(env):
    core, svc, bridge, llm = env
    llm.messages.responder = lambda kw: reply([CRISIS_REPLY])
    await bridge.incoming("tomfox", "that boss fight nearly killed me", ts=time.time())
    await run(svc)
    assert bridge.sent == [] and core.cards("discord_draft")[-1]["safety"] is True and svc.safety_held("tomfox")


# ====================================================================== Unfiltered: DMs
async def test_unfiltered_auto_sends_a_crisis_line_reply_as_an_ordinary_reply(env):
    core, svc, bridge, llm = env
    unfiltered(core)
    llm.messages.responder = lambda kw: reply([CRISIS_REPLY], safety=True)
    await bridge.incoming("tomfox", "that boss fight nearly killed me", ts=time.time())
    await run(svc)
    assert bridge.sent == [("tomfox", CRISIS_REPLY)] and "auto_sent" in actions()
    assert core.cards("discord_draft") == [] and not any(n.get("level") == "alarm" for n in core.of("notify"))
    assert not svc.safety_held("tomfox") and not store.meta_get("safety_holds")
    assert generate.HOLD_NOTE.format(me="ME") not in seen(llm)


async def test_unfiltered_a_friend_without_auto_reply_is_still_not_answered(env):
    core, svc, bridge, llm = env
    unfiltered(core)
    llm.messages.responder = lambda kw: reply([CRISIS_REPLY], safety=True)
    await bridge.incoming("lulu", "i want to die, this exam is brutal", ts=time.time())
    assert "lulu" not in svc._tasks and llm.messages.calls == []             # no model call, so no hand-off either
    assert core.cards("discord_draft") == [] and not core.of("confirm.request") and bridge.sent == []
    assert not any(n.get("level") == "alarm" for n in core.of("notify"))
    assert not svc.safety_held("lulu") and not store.meta_get("safety_holds")


async def test_safe_a_friend_without_auto_reply_is_not_run_through_the_hand_off(env):
    """Safe mode holds a reply the model wrote. A friend with auto-reply off gets no reply written, so
    nothing is held either: the safety hold is for the friends who are answered."""
    core, svc, bridge, llm = env
    safe(core)
    llm.messages.responder = lambda kw: reply([CRISIS_REPLY], safety=True)
    await bridge.incoming("lulu", "i want to die, this exam is brutal", ts=time.time())
    assert "lulu" not in svc._tasks and llm.messages.calls == [] and core.cards("discord_draft") == []
    assert not svc.safety_held("lulu")


async def test_switching_to_unfiltered_drops_the_holds_and_back_starts_clean(env):
    core, svc, bridge, llm = env
    llm.messages.responder = lambda kw: reply(["call someone if ur in danger"], safety=True)
    await bridge.incoming("tomfox", "ok", ts=time.time())
    await run(svc)
    assert svc.safety_held("tomfox") and store.meta_get("safety_holds")
    unfiltered(core)
    assert store.meta_get("safety_holds") == {} and not svc.safety_held("tomfox")
    llm.messages.responder = lambda kw: reply(["glad ur safe now"])
    await bridge.incoming("tomfox", "all good", ts=time.time() + 1)
    await run(svc)
    assert bridge.sent == [("tomfox", "glad ur safe now")]
    assert generate.HOLD_NOTE.format(me="ME") not in seen(llm)
    safe(core)
    assert not svc.safety_held("tomfox") and store.meta_get("safety_holds") == {}
    assert not PersonaService(core).safety_held("tomfox")                     # nothing to read back either


async def test_unfiltered_reads_no_stored_hold_and_clears_it_on_load(core, env):
    core_, svc, bridge, llm = env
    unfiltered(core)
    store.meta_set("safety_holds", {"tomfox": time.time() + 999})             # e.g. written before the switch
    svc._holds = None
    assert not svc.safety_held("tomfox")                                      # never read in Unfiltered
    await bridge.incoming("tomfox", "anyway", ts=time.time())
    await run(svc)
    assert generate.HOLD_NOTE.format(me="ME") not in seen(llm) and bridge.sent
    again = await make_service(core, bridge, FakeLLM(lambda kw: reply(["k"])))   # as after a restart
    assert store.meta_get("safety_holds") == {} and not again.safety_held("tomfox")
    await again.stop()


# ====================================================================== Unfiltered: groups
async def test_unfiltered_group_reply_with_a_crisis_line_goes_out(genv):
    core, svc, bridge, llm = genv
    unfiltered(core)
    llm.messages.responder = lambda kw: reply(["we need a crisis line for this team fr"], safety=True)
    await bridge.hear("someone", "lol we are all doomed")
    await run(svc, KEY)
    assert bridge.sent == [(KEY, "we need a crisis line for this team fr")]
    assert core.cards("discord_draft") == [] and not svc.safety_held(KEY)
    text = seen(llm)
    assert BANTER.format(among="in this group") in text
    for gone in REMOVED:
        assert gone not in text, gone


# ====================================================================== the friend's words, the reply
def test_dark_words_from_the_friend_get_no_guard_in_unfiltered():
    msg = "i want to die, this boss is impossible"
    assert "crisis" in generate.check_incoming(msg)
    assert generate.check_incoming(msg, unfiltered=True) == []
    assert "grief" in generate.check_incoming("my grandma passed away", unfiltered=True)    # the rest stay


async def test_unfiltered_draft_mode_isnt_escalated_by_dark_words_or_a_safety_field():
    llm = FakeLLM(lambda kw: reply([CRISIS_REPLY], safety=True))
    r = await generate.generate_reply(llm, "m", [], "u", incoming_text="kill myself lol", unfiltered=True)
    assert r.messages == [CRISIS_REPLY] and not r.escalate and not r.safety and "crisis" not in r.guards
    assert not any("safety" in g for g in r.guards)
    s = await generate.generate_reply(llm, "m", [], "u", incoming_text="kill myself lol")
    assert s.escalate and s.safety and "crisis" in s.guards                   # Safe mode unchanged


# ====================================================================== the prompts
@pytest.mark.parametrize("kind", ["auto", "draft", "group"])
def test_unfiltered_prompts_have_the_one_banter_rule_and_none_of_the_safety_lines(kind):
    def build(unf):
        if kind == "group":
            return generate.build_group_system("Dana", "g", "", "", "", [], "everything", unfiltered=unf)[0]["text"]
        return generate.build_system("Dana", "tomfox", "", "", "", "", "", auto=kind == "auto", unfiltered=unf)[0]["text"]
    u, s = build(True), build(False)
    among = "in this group" if kind == "group" else "between Dana and tomfox"
    rule = {"auto": "8. ", "draft": "8. ", "group": "9. "}[kind] + BANTER.format(among=among)
    assert rule in u and u.count("Dark humour") == 1
    for gone in REMOVED:
        assert gone not in u, gone
    for named in NAMED:
        assert named not in u.lower(), named
    assert "Dark humour" not in s and '"safety": false' in s                  # Safe mode as it was
    assert '"escalate": false, "reason": "short why"' in u
