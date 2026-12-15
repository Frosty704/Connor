"""A reply that keeps opening or ending the way the last ones did, and which profile made each logged reply.

The chat the model reads shows the account's own earlier replies, auto-sent ones included, as plain
"ME" lines. A voice that starts a reply with a name or ends it on an emoji then sees that habit in
every line it is shown, and keeps it. Fake bridge and model."""
from __future__ import annotations

import asyncio
import json

import pytest
from persona_helpers import FRIENDS, FakeBridge, FakeLLM, core, isolated, make_service, reply_json, settings  # noqa: F401

from connor.db import db
from connor.modules.discord.persona import generate as G
from connor.personas import store as pstore

CARD = "WHO: Harbor Cook, a ship's cook, gruff and kind\nSPEECH: short sentences\nLINES:\n- Sit down."
GRIN = "\U0001F604"


def me(text):
    return {"author": "me", "text": text, "ts": 1.0}


def them(text):
    return {"author": "them", "text": text, "ts": 1.0}


def echoing():
    """Four replies that open on the same word and end on the same emoji."""
    return [me(f"Sailor. the tide is {w} {GRIN}") for w in ("in", "out", "high", "low")]


# --------------------------------------------------------------------------- reading the habit
def test_a_shared_opener_and_closer_are_found():
    assert G.echoes(echoing()) == ("sailor", GRIN)


def test_two_alike_is_not_a_habit():
    chat = [me("Sailor. one"), me("Sailor. two"), me("other words here"), me("something else entirely")]
    assert G.echoes(chat) == ("", "")


def test_only_the_last_few_count():
    chat = echoing() + [me("no pattern in this one"), me("or in this one"), me("nor this other one")]
    assert G.echoes(chat) == ("", "")


def test_the_friends_lines_do_not_count():
    assert G.echoes([them(f"Sailor. hello {GRIN}")] * 4) == ("", "")


def test_a_lone_emoji_or_word_is_a_reaction_not_a_habit():
    assert G.echoes([me(GRIN)] * 4) == ("", "")
    assert G.echoes([me("ye")] * 4) == ("", "")


def test_a_custom_emoji_closer_is_found():
    chat = [me(f"on it, {w} :cheer:") for w in ("one", "two", "three", "four")]
    assert G.echoes(chat)[1] == ":cheer:"


# --------------------------------------------------------------------------- the prompt
def test_the_request_tells_the_model_the_habit_is_not_to_continue():
    out = G.build_user_content("Pat", echoing() + [them("hello")], {"text": "hello"}, None)
    assert '"sailor"' in out and GRIN in out and "must not" in out


def test_no_habit_no_note():
    out = G.build_user_content("Pat", [me("a b"), them("hello")], {"text": "hello"}, None)
    assert "must not" not in out


def test_a_group_request_gets_the_note_too():
    out = G.build_group_content("book club", echoing(), [{"author": "them", "name": "Pat", "text": "hi", "ts": 1.0}])
    assert '"sailor"' in out and "must not" in out


# --------------------------------------------------------------------------- the backstop
def test_the_opener_and_the_emoji_are_cut_from_a_reply_that_says_more():
    msgs, changed = G.limit_echo([f"Sailor. the tide is up {GRIN}"], echoing())
    assert changed and msgs == ["the tide is up"]


def test_a_reply_that_is_only_the_habit_is_kept():
    msgs, changed = G.limit_echo(["Sailor."], echoing())
    assert msgs == ["Sailor."] and not changed
    msgs, changed = G.limit_echo([GRIN], echoing())
    assert msgs == [GRIN] and not changed


def test_a_reply_that_does_not_repeat_is_left_alone():
    assert G.limit_echo(["the tide is up"], echoing()) == (["the tide is up"], False)


@pytest.mark.parametrize("lead", ["not", "don't", "never", "i", "no", "lol"])
def test_a_lead_word_the_sentence_needs_is_never_cut(lead):
    """3 of ME's last 4 open on it, but it runs straight into the sentence: not an opener at all."""
    chat = [me(f"{lead} {w} {GRIN}") for w in ("funny", "doing that", "so", "sure")]
    assert G.echoes(chat) == ("", GRIN)
    msgs, changed = G.limit_echo([f"{lead} touch that {GRIN}"], chat)
    assert msgs == [f"{lead} touch that"] and changed             # only the emoji goes
    msgs, changed = G.limit_echo([f"{lead} touch that"], chat)
    assert msgs == [f"{lead} touch that"] and not changed


@pytest.mark.parametrize("text,cut", [("not funny", False), ("don't touch that", False), ("never doing that", False),
                                      ("I think so", False), ("no I didn't do it", False),
                                      ("Sam. you in?", True), ("Sam, you in?", True), ("sam... you in?", True)])
def test_only_a_name_that_stands_alone_is_trimmed(text, cut):
    chat = [me("Sam. one"), me("Sam, two"), me("sam! three"), me("something else")]
    assert G.echoes(chat)[0] == "sam"
    msgs, changed = G.limit_echo([text], chat)
    assert changed is cut and msgs == ([text.split(None, 1)[1]] if cut else [text])


@pytest.mark.parametrize("text", ["No. That's fine", "Yes, do it", "Wait. not yet", "nope, never", "Okay, fine", "Sorry. my bad"])
def test_a_punctuated_word_that_carries_meaning_is_never_a_habit_and_never_cut(text):
    """Cutting 'No.' from 'No. That's fine' would flip the reply."""
    lead = text.split(None, 1)[0]
    chat = [me(f"{lead} {w}") for w in ("one", "two", "three", "four")]
    assert G.echoes(chat) == ("", "")                                 # not counted as a habit
    out = G.build_user_content("Pat", chat + [them("hello")], {"text": "hello"}, None)
    assert "started with" not in out and "must not" not in out        # so no note either
    assert G.limit_echo([text], chat) == ([text], False)              # and not cut
    # even beside a real habit, the reply's own meaning word stays
    sam = [me("Sam. one"), me("Sam, two"), me("sam! three"), me("something else")]
    assert G.echoes(sam)[0] == "sam"
    assert G.limit_echo([text], sam) == ([text], False)


def test_a_name_is_still_a_habit_beside_the_meaning_words():
    chat = [me("No. one"), me("Sam. two"), me("Sam, three"), me("Sam! four")]
    assert G.echoes(chat)[0] == "sam"
    assert G.limit_echo(["Sam. you in?"], chat) == (["you in?"], True)
    assert G.limit_echo(["No. That's fine"], chat) == (["No. That's fine"], False)


def test_a_reply_that_runs_the_name_into_the_sentence_is_kept():
    chat = [me(f"Sam. {w}") for w in ("one", "two", "three", "four")]
    assert G.limit_echo(["Sam is late"], chat) == (["Sam is late"], False)


def test_a_first_word_without_punctuation_is_not_a_habit():
    chat = [me(f"{w} one") for w in ("Sam", "sam", "SAM", "Sam")]
    assert G.echoes(chat) == ("", "")
    assert G.limit_echo(["Sam. you in?"], chat) == (["Sam. you in?"], False)


def test_the_owners_stock_words_are_not_put_in_the_note():
    chat = [me(f"lol {w}") for w in ("one", "two", "three", "four")] + [me("i think so")] * 3 + [them("hello")]
    out = G.build_user_content("Pat", chat, {"text": "hello"}, None)
    assert "started with" not in out and "must not" not in out


# --------------------------------------------------------------------------- through the service
def voice(master="A longer master about the cook."):
    pid = pstore.create("Harbor Cook")["id"]
    pstore.write_user(pstore.card_path(pid), CARD)
    pstore.write_user(pstore.master_path(pid), master)
    return pid


def assign(core, pid=None, detail="card", **friend_extra):
    fr = [dict(f) for f in FRIENDS]
    if pid:
        fr[0].update({"profile": pid})
    fr[0].update(friend_extra)
    core.settings.update({"modules": {"discord": {"friends": fr}}})
    if pid:                                    # how much of the voice is sent is the voice's own setting
        core.settings.update({"persona": {"voice_send": {pid: detail}}})


async def test_a_voice_that_keeps_repeating_itself_is_trimmed(core):
    assign(core, voice())
    llm = FakeLLM(lambda kw: reply_json([f"Sailor. the tide is up {GRIN}"]))
    svc = await make_service(core, FakeBridge(), llm)
    chat = echoing() + [them("how is the water")]
    r = await svc.generate(svc.find_friend("tomfox"), chat, {"text": "how is the water", "ts": 2.0})
    assert r.messages == ["the tide is up"] and "repeated opener/emoji trimmed" in r.guards
    sent = llm.messages.calls[-1]["messages"][0]["content"]
    assert "must not" in sent


async def test_a_voice_is_not_trimmed_for_a_habit_the_model_was_not_shown(core):
    """The note reads the last RECENT_IN_PROMPT messages; the trim reads the same window."""
    assign(core, voice())
    llm = FakeLLM(lambda kw: reply_json([f"Sailor. the tide is up {GRIN}"]))
    svc = await make_service(core, FakeBridge(), llm)
    chat = echoing() + [them(f"filler {n}") for n in range(G.RECENT_IN_PROMPT)]
    r = await svc.generate(svc.find_friend("tomfox"), chat, {"text": "how is the water", "ts": 2.0})
    assert r.messages == [f"Sailor. the tide is up {GRIN}"] and "repeated opener/emoji trimmed" not in r.guards
    assert "must not" not in llm.messages.calls[-1]["messages"][0]["content"]


async def test_a_voice_whose_first_word_the_sentence_needs_is_not_cut(core):
    assign(core, voice())
    llm = FakeLLM(lambda kw: reply_json(["not funny"]))
    svc = await make_service(core, FakeBridge(), llm)
    chat = [me(f"not {w}") for w in ("in", "out", "high", "low")] + [them("how is the water")]
    r = await svc.generate(svc.find_friend("tomfox"), chat, {"text": "how is the water", "ts": 2.0})
    assert r.messages == ["not funny"] and "repeated opener/emoji trimmed" not in r.guards


async def test_the_owners_own_habits_are_not_trimmed(core):
    llm = FakeLLM(lambda kw: reply_json(["Sailor. the tide is up"]))
    svc = await make_service(core, FakeBridge(), llm)
    chat = [me(f"Sailor. the tide is {w}") for w in ("in", "out", "high", "low")] + [them("how is the water")]
    r = await svc.generate(svc.find_friend("tomfox"), chat, {"text": "how is the water", "ts": 2.0})
    assert r.messages == ["Sailor. the tide is up"] and "repeated opener/emoji trimmed" not in r.guards


# --------------------------------------------------------------------------- which profile made it
def metas(action):
    return [json.loads(r["meta"]) if r["meta"] else None
            for r in db.query_sync("SELECT meta FROM persona_log WHERE action=? ORDER BY id", (action,))]


async def run(svc, key="tomfox"):
    await asyncio.gather(svc._tasks[key], return_exceptions=True)


@pytest.mark.parametrize("detail", ["card", "full"])
async def test_an_auto_sent_reply_records_its_profile_and_detail(core, detail):
    pid = voice()
    assign(core, pid, detail)
    bridge = FakeBridge()
    svc = await make_service(core, bridge, FakeLLM(lambda kw: reply_json(["Eat first."])))
    await bridge.incoming("tomfox", "hungry")
    await run(svc)
    assert metas("auto_sent") == [{"profile": pid, "detail": detail}]


async def test_the_owners_profile_is_recorded_too(core):
    bridge = FakeBridge()
    svc = await make_service(core, bridge, FakeLLM(lambda kw: reply_json(["ye"])))
    await bridge.incoming("tomfox", "hungry")
    await run(svc)
    assert metas("auto_sent")[0]["profile"] == pstore.ME


async def test_a_draft_you_ask_for_records_its_profile_and_detail(core):
    pid = voice()
    fr = [dict(f) for f in FRIENDS]
    fr[1].update({"profile": pid})
    core.settings.update({"modules": {"discord": {"friends": fr}}, "persona": {"voice_send": {pid: "card"}}})
    bridge = FakeBridge()
    bridge.add("lulu", "them", "hungry")
    svc = await make_service(core, bridge, FakeLLM(lambda kw: reply_json(["Eat first."])))
    await svc.draft_for("lulu")
    assert metas("draft") == [{"profile": pid, "detail": "card"}]


async def test_a_friend_without_auto_reply_logs_no_voice(core):
    """Nothing is generated for them, so the skipped row has no meta: the tab shows no voice for it."""
    bridge = FakeBridge()
    svc = await make_service(core, bridge, FakeLLM(lambda kw: reply_json(["never sent"])))
    await bridge.incoming("lulu", "hungry")
    assert metas("skipped") == [None] and "lulu" not in svc._tasks


async def test_a_skipped_reply_records_its_profile_and_detail(core):
    pid = voice()
    assign(core, pid, "full")
    bridge = FakeBridge()
    svc = await make_service(core, bridge, FakeLLM(lambda kw: reply_json([])))
    await bridge.incoming("tomfox", "hungry")
    await run(svc)
    assert metas("skipped") == [{"profile": pid, "detail": "full"}]


async def test_an_aborted_reply_records_its_profile_and_detail(core):
    pid = voice()
    assign(core, pid, "card")
    bridge = FakeBridge()
    svc = await make_service(core, bridge, FakeLLM(lambda kw: reply_json(["Eat first."])))

    async def sleep(s):
        bridge.add("tomfox", "me", "typed by the owner")
    svc._sleep = sleep
    await bridge.incoming("tomfox", "hungry")
    await run(svc)
    assert metas("aborted") == [{"profile": pid, "detail": "card"}]


async def test_a_reply_that_failed_before_any_prompt_records_nothing(core):
    assign(core, voice())
    bridge = FakeBridge()
    svc = await make_service(core, bridge, FakeLLM(lambda kw: reply_json(["never asked"])))

    async def no_client(model):
        return None
    svc.client = no_client                                # no model client: nothing was built
    reply = await svc.generate(svc.find_friend("tomfox"), [], {"text": "hi", "ts": 1.0})
    assert reply.log_meta() is None


# --------------------------------------------------------------------------- the voice shown in the tabs
async def test_the_log_command_and_the_chat_carry_the_voice_of_an_auto_sent_reply(core):
    pid = voice()
    assign(core, pid, "card")
    bridge = FakeBridge()
    svc = await make_service(core, bridge, FakeLLM(lambda kw: reply_json(["Eat first."])))
    await bridge.incoming("tomfox", "hungry")
    await run(svc)
    rows = (await core.hub.handlers["persona.log"]({"limit": 20}, None))["log"]
    sent = next(r for r in rows if r["action"] == "auto_sent")
    assert (sent["profile"], sent["detail"]) == (pid, "card")                 # Recent activity's Voice column
    incoming = next(r for r in rows if r["action"] == "incoming")
    assert "profile" not in incoming and "detail" not in incoming            # nothing was generated for it
    items, _ = await svc.history_items("tomfox", 50, None)
    out = next(i for i in items if i.get("via") == "auto")
    assert (out["profile"], out["detail"]) == (pid, "card")                   # the chat's "auto sent" badge
    live = core.of("persona.sent")[-1]
    assert live["auto"] is True and (live["profile"], live["detail"]) == (pid, "card")


async def test_a_row_from_before_the_meta_was_kept_shows_no_voice(core):
    """An old auto_sent row has no meta (written before c412d7d): no keys at all, never 'unknown'."""
    bridge = FakeBridge()
    svc = await make_service(core, bridge, FakeLLM(lambda kw: reply_json(["x"])))
    await db.execute("INSERT INTO persona_log(ts, friend, action, incoming, messages) VALUES(?,?,?,?,?)",
                     (1_700_000_000.0, "tomfox", "auto_sent", "yo", json.dumps(["ye"])))
    await db.execute("INSERT INTO persona_log(ts, friend, action, incoming, messages, meta) VALUES(?,?,?,?,?,?)",
                     (1_700_000_100.0, "tomfox", "auto_sent", "yo", json.dumps(["ye"]), "not json"))
    rows = (await core.hub.handlers["persona.log"]({"limit": 20}, None))["log"]
    assert all("profile" not in r and "detail" not in r for r in rows if r["action"] == "auto_sent")
    items, _ = await svc.history_items("tomfox", 50, None)
    assert [i for i in items if i.get("via") == "auto"] and all("profile" not in i for i in items)


def test_voice_of_reads_a_string_or_a_dict_and_nothing_else():
    from connor.modules.discord.persona.service import voice_of
    assert voice_of('{"profile": "me", "detail": "full"}') == {"profile": "me", "detail": "full"}
    assert voice_of({"profile": "harbor-cook"}) == {"profile": "harbor-cook", "detail": ""}
    for nothing in (None, "", "{}", "[1]", "not json", {"detail": "card"}, {"profile": ""}, 7):
        assert voice_of(nothing) == {}, nothing
