"""The persona in group DMs: three modes, one reply about the conversation, and nothing from a
group or a friend's private chat ending up where it doesn't belong. Fake bridge and model."""
from __future__ import annotations

import asyncio
import json
import time

import pytest

from connor.db import db
from connor.modules.discord.common import group_key
from connor.modules.discord.persona import generate, groups as G, store

from persona_helpers import FakeBridge, FakeLLM, FakeVoice, make_service, reply_json

CH = "1500000000000000001"
KEY = group_key(CH)
QUIET, MAX_WAIT, GAP = 45.0, 180.0, 180.0


class Bridge(FakeBridge):
    """A group chat as the bridge shows it: authors are names, ids are snowflake-like numbers."""

    def __init__(self):
        super().__init__()
        self.next_id = 1000
        self.status = {"account": {"display": "Dana", "username": "dana_d"}, "last_error": ""}
        self.state = "ready"
        self.started_with = None
        self.last_send_status = "confirmed"
        self.last_reply = {}
        self.names = {CH: "book club"}
        self.replies: list[str] = []
        self.blind = False

    def known_groups(self):
        return [{"id": k, "name": v, "configured": True} for k, v in self.names.items()]

    def readiness(self):
        return self.state

    async def ensure_ready(self, start=None, timeout=45):
        self.started_with = (start, timeout)
        return self.state

    def not_ready_text(self, st):
        return f"Background Discord is {st} - nothing was sent."

    def msg(self, author, name, text, ts=None, **kw):
        self.next_id += 1
        return {"author": author, "name": name, "text": text, "ts": ts or time.time(), "id": str(self.next_id),
                "attachments": [], **kw}

    def say(self, name, text, **kw):
        m = self.msg("them", name, text, **kw)
        self.convs.setdefault(KEY, []).append(m)
        return m

    async def hear(self, name, text, **kw):
        m = self.say(name, text, **kw)
        await self.cb(KEY, dict(m))
        return m

    def owner(self, text, **kw):
        m = self.msg("me", "Dana", text, **kw)
        self.convs.setdefault(KEY, []).append(m)
        return m

    async def recent_messages(self, friend, limit=30):
        return [] if self.blind else [dict(m) for m in self.convs.get(friend, [])][-limit:]

    async def send(self, friend, text, reply_to=None):
        if self.fail_send:
            return False
        self.sent.append((friend, text))
        self.replies.append(reply_to or "")
        self.convs.setdefault(friend, []).append(self.msg("me", "Dana", text))
        return True


@pytest.fixture
async def env(core):
    core.services["voice"] = FakeVoice()
    core.settings.update({"modules": {"discord": {
        "groups": [{"id": CH, "name": "book club", "mode": "everything"}], "reply_delay_s": [2, 8],
        "group_quiet_s": QUIET, "group_max_wait_s": MAX_WAIT, "group_min_gap_s": GAP,
        "self_aliases": ["Dee"], "self_names": ["Dana"]}}})
    bridge = Bridge()
    llm = FakeLLM(lambda kw: reply_json(["ha that book"], 0.9))
    svc = await make_service(core, bridge, llm)
    clock = Clock(svc)
    yield core, svc, bridge, llm, clock
    await svc.stop()


class Clock:
    """Time for the group desk: a wait runs what's scheduled in it, then jumps."""

    def __init__(self, svc):
        self.t = time.time()
        self.events: list[tuple[float, object]] = []
        self.svc = svc
        svc.groups._now = lambda: self.t
        svc.groups._wait = self.wait

    def at(self, offset, fn):
        self.events.append((self.t + offset, fn))
        self.events.sort(key=lambda e: e[0])

    async def wait(self, st, seconds):
        end = self.t + seconds
        while self.events and self.events[0][0] <= end:
            at, fn = self.events.pop(0)
            self.t = max(self.t, at)
            await fn()
            if st.wake.is_set():
                st.wake.clear()
                return
        self.t = end


def mode(core, m, **kw):
    core.settings.update({"modules": {"discord": {"groups": [{"id": CH, "name": "book club", "mode": m, **kw}]}}})


async def done(svc):
    t = svc._tasks.get(KEY)
    if t is not None:
        await asyncio.gather(t, return_exceptions=True)


def logged(action=None):
    rows = db.query_sync("SELECT action, friend, reason, incoming, messages FROM persona_log ORDER BY id")
    return [r for r in rows if action is None or r["action"] == action]


def request_text(llm, n=-1):
    kw = llm.messages.calls[n]
    system = "\n".join(b["text"] for b in kw["system"])
    c = kw["messages"][0]["content"]
    user = c if isinstance(c, str) else "\n".join(b.get("text", "") for b in c)
    return system + "\n" + user


# ---------------------------------------------------------------------- when a reply is due
def test_everything_waits_for_quiet():
    assert G.reply_due("everything", 100, 130, 0, 45, 180, 0, 2.5) == 175


def test_everything_stops_waiting_at_the_maximum():
    assert G.reply_due("everything", 100, 279, 0, 45, 180, 0, 2.5) == 280


def test_everything_keeps_the_gap_between_replies():
    assert G.reply_due("everything", 100, 130, 150, 45, 180, 180, 2.5) == 330


def test_addressed_is_quick_but_not_instant():
    assert G.reply_due("addressed", 100, 100, 0, 45, 180, 180, 2.5) == 102.5
    assert G.reply_due("addressed", 100, 100, 95, 45, 180, 180, 2.5) == 115


def test_addressed_gap_can_be_shorter_than_the_default():
    assert G.reply_due("addressed", 100, 100, 95, 45, 180, 5, 2.5) == 102.5


@pytest.mark.parametrize("text, hit", [
    ("hey Dana look", True), ("DANA?", True), ("dana, you there", True), ("@Dana hi", True), ("ask dee", True),
    ("danarchy rules", False), ("the dean", False), ("Dee's book", True), ("", False)])
def test_says_name(text, hit):
    assert G.says_name(text, ["Dana", "Dee"]) is hit


def test_a_one_letter_name_never_matches():
    assert G.says_name("a b c", ["a"]) is False


def test_since_me():
    a, b, c, d = ({"author": x, "id": i} for i, x in enumerate(["them", "me", "them", "them"]))
    assert G.since_me([a, b, c, d]) == [c, d] and G.since_me([a]) == [a] and G.since_me([a, b]) == []


# ---------------------------------------------------------------------- off
async def test_off_reads_and_shows_and_stays_quiet(env):
    core, svc, bridge, llm, clock = env
    mode(core, "off")
    await bridge.hear("lulu", "Dana are you there")
    assert llm.messages.calls == [] and bridge.sent == [] and KEY not in svc._tasks
    ev = core.of("persona.incoming")[-1]
    assert (ev["friend"], ev["author"], ev["name"], ev["text"], ev["group"]) == \
        (KEY, "them", "lulu", "Dana are you there", True)
    assert [m["name"] for m in store.group_recent(CH)] == ["lulu"]


async def test_a_group_that_isnt_set_up_is_off(env):
    core, svc, bridge, llm, clock = env
    core.settings.update({"modules": {"discord": {"groups": []}}})
    await bridge.hear("lulu", "Dana are you there")
    assert llm.messages.calls == [] and bridge.sent == []
    assert store.group_recent(CH)


async def test_persona_disabled_and_paused_stay_quiet(env):
    core, svc, bridge, llm, clock = env
    core.settings.update({"modules": {"discord": {"persona_enabled": False}}})
    await bridge.hear("lulu", "anyone")
    core.settings.update({"modules": {"discord": {"persona_enabled": True}}})
    await svc.pause(5)
    await bridge.hear("lulu", "anyone now")
    await done(svc)
    assert llm.messages.calls == []


# ---------------------------------------------------------------------- addressed
@pytest.mark.parametrize("text", ["Dana what do you think", "ask Dee", "dana_d look at this", "hey DANA"])
async def test_addressed_answers_its_names(env, text):
    core, svc, bridge, llm, clock = env
    mode(core, "addressed")
    await bridge.hear("lulu", text)
    await done(svc)
    assert bridge.sent == [(KEY, "ha that book")]
    assert "spoke to ME" in request_text(llm)


async def test_addressed_ignores_the_rest(env):
    core, svc, bridge, llm, clock = env
    mode(core, "addressed")
    await bridge.hear("lulu", "what are we reading")
    await bridge.hear("oakley", "the danish one")
    assert KEY not in svc._tasks                     # not even a read: opening a chat isn't free
    await done(svc)
    assert llm.messages.calls == [] and bridge.sent == []


async def test_addressed_a_reply_to_the_owners_message(env):
    core, svc, bridge, llm, clock = env
    mode(core, "addressed")
    mine = bridge.owner("i finished it")
    await svc.groups.arrive(KEY, dict(mine), trigger=True)
    await bridge.hear("lulu", "no way", reply_to=mine["id"])
    await done(svc)
    assert len(bridge.sent) == 1


async def test_addressed_a_reply_whose_target_isnt_stored_goes_by_its_name(env):
    core, svc, bridge, llm, clock = env
    mode(core, "addressed")
    await bridge.hear("lulu", "no way", reply_to="999", reply_to_name="Dana")
    await done(svc)
    assert len(bridge.sent) == 1


async def test_addressed_a_reply_to_someone_else_is_not_to_the_owner(env):
    core, svc, bridge, llm, clock = env
    mode(core, "addressed")
    theirs = await bridge.hear("oakley", "i finished it")
    await bridge.hear("lulu", "no way", reply_to=theirs["id"], reply_to_name="oakley")
    await done(svc)
    assert bridge.sent == []


async def test_the_owners_own_message_never_sets_it_off(env):
    core, svc, bridge, llm, clock = env
    mode(core, "addressed")
    await svc.groups.on_message(KEY, bridge.owner("Dana here, hi all"))
    await done(svc)
    assert llm.messages.calls == []


# ---------------------------------------------------------------------- everything
async def test_one_reply_for_the_whole_conversation(env):
    """Two people talk: it waits for them to stop, and comments once."""
    core, svc, bridge, llm, clock = env
    start = clock.t
    await bridge.hear("lulu", "did you finish the book")
    for i, (who, text) in enumerate([("oakley", "almost"), ("lulu", "the ending though"), ("oakley", "no spoilers"),
                                     ("lulu", "fine fine")], 1):
        clock.at(i * 10, lambda w=who, t=text: bridge.hear(w, t))
    await done(svc)
    assert len(llm.messages.calls) == 1 and len(bridge.sent) == 1
    assert clock.t >= start + 40 + QUIET
    text = request_text(llm)
    for line in ("lulu: did you finish the book", "oakley: almost", "lulu: the ending though", "oakley: no spoilers",
                 "lulu: fine fine"):
        assert line in text
    assert len(logged("group_sent")) == 1 and logged("auto_sent") == []


async def test_chat_that_never_settles_gets_a_reply_at_the_maximum(env):
    core, svc, bridge, llm, clock = env
    start = clock.t
    await bridge.hear("lulu", "go")
    for i in range(1, 40):
        clock.at(i * 10, lambda n=i: bridge.hear("oakley", f"line {n}"))
    t = svc._tasks[KEY]
    first: list[float] = []
    real = bridge.send

    async def send(friend, text, reply_to=None):
        first.append(clock.t)
        clock.events.clear()              # nobody says anything after this reply
        return await real(friend, text, reply_to)
    bridge.send = send
    await asyncio.gather(t, return_exceptions=True)
    assert len(first) == 1 and MAX_WAIT - 1 <= first[0] - start < MAX_WAIT + 25


async def test_fast_chat_doesnt_get_a_reply_every_few_seconds(env):
    core, svc, bridge, llm, clock = env
    await bridge.hear("lulu", "first")
    await done(svc)
    first_at = clock.t
    assert len(bridge.sent) == 1
    await bridge.hear("oakley", "second")
    await done(svc)
    assert len(bridge.sent) == 2
    assert clock.t - first_at >= GAP - 1


async def test_a_group_has_no_hourly_limit_and_no_quiet_hours(env):
    """Neither is a setting any more: with the gap at 0, every window gets its reply, however many an hour."""
    core, svc, bridge, llm, clock = env
    core.settings.update({"modules": {"discord": {"group_min_gap_s": 0}}})
    for i in range(8):
        await bridge.hear("lulu", f"message {i}")
        await done(svc)
    assert len(bridge.sent) == 8
    assert not [r for r in logged("skipped") if "hour" in r["reason"] or "quiet" in r["reason"]]
    assert not hasattr(svc, "quiet_now")


async def test_pause_cancels_a_waiting_reply(env):
    core, svc, bridge, llm, clock = env

    async def stuck(st, seconds):
        await asyncio.sleep(30)
    svc.groups._wait = stuck
    await bridge.hear("lulu", "anyone")
    await asyncio.sleep(0.01)
    await svc.pause(5)
    await done(svc)
    assert llm.messages.calls == [] and bridge.sent == []


async def test_turning_the_group_off_while_it_waits(env):
    core, svc, bridge, llm, clock = env

    async def off(st, seconds):
        mode(core, "off")
        clock.t += seconds
    svc.groups._wait = off
    await bridge.hear("lulu", "anyone")
    await done(svc)
    assert llm.messages.calls == [] and bridge.sent == []


async def test_nothing_to_add_stays_quiet_with_no_second_try(env):
    """The deliberate exception: in a group, nobody is owed a reply."""
    core, svc, bridge, llm, clock = env
    llm.messages.responder = lambda kw: reply_json([], 0.5, reason="nothing to add")
    await bridge.hear("lulu", "anyone")
    await done(svc)
    assert len(llm.messages.calls) == 1 and bridge.sent == []
    assert logged("skipped")[-1]["reason"] == "nothing to add"
    assert db.query_sync("SELECT id FROM persona_drafts") == []


async def test_a_failed_send_is_logged_and_makes_no_draft(env):
    core, svc, bridge, llm, clock = env
    bridge.fail_send = True
    await bridge.hear("lulu", "anyone")
    await done(svc)
    assert logged("send_failed") and logged("group_sent") == []
    assert db.query_sync("SELECT id FROM persona_drafts") == []


async def test_more_said_during_the_delay_is_taken_in_once(env):
    core, svc, bridge, llm, clock = env

    async def sleep(s):
        if len(llm.messages.calls) == 1:
            bridge.say("oakley", "wait what about chapter 9")
    svc._sleep = sleep
    await bridge.hear("lulu", "anyone")
    await done(svc)
    assert len(llm.messages.calls) == 2 and len(bridge.sent) == 1
    assert "wait what about chapter 9" in request_text(llm)


async def test_a_reply_says_one_thing(env):
    core, svc, bridge, llm, clock = env
    llm.messages.responder = lambda kw: reply_json(["one", "two", "three"], 0.9)
    await bridge.hear("lulu", "anyone")
    await done(svc)
    assert [t for _, t in bridge.sent] == ["one", "two"]


async def test_reply_to_is_used_when_the_model_names_a_message(env):
    core, svc, bridge, llm, clock = env
    a = await bridge.hear("lulu", "first topic")
    await bridge.hear("oakley", "second topic")
    llm.messages.responder = lambda kw: json.dumps({"messages": ["about the first"], "reply_to": "1", "confidence": 0.9})
    await done(svc)
    assert bridge.replies == [a["id"]]


async def test_a_reply_target_it_wasnt_given_is_dropped(env):
    core, svc, bridge, llm, clock = env
    await bridge.hear("lulu", "first topic")
    llm.messages.responder = lambda kw: json.dumps({"messages": ["hi"], "reply_to": "7", "confidence": 0.9})
    await done(svc)
    assert bridge.replies == [""]


async def test_the_prefix_goes_out_and_stays_out_of_the_model(env):
    core, svc, bridge, llm, clock = env
    mode(core, "everything", prefix="[connor]")
    old = bridge.owner("[connor] an earlier line")
    await svc.groups.arrive(KEY, dict(old), trigger=False)
    await bridge.hear("lulu", "anyone")
    await done(svc)
    assert "[connor]" not in request_text(llm) and "ME: an earlier line" in request_text(llm)


# ---------------------------------------------------------------------- the owner speaks
async def test_owner_writing_in_discord_stands_it_down(env):
    core, svc, bridge, llm, clock = env

    async def sleep(s):
        bridge.owner("i got this one")
    svc._sleep = sleep
    await bridge.hear("lulu", "anyone")
    await done(svc)
    assert bridge.sent == [] and logged("aborted")[-1]["reason"] == "you replied yourself"


async def test_owner_seen_by_the_bridge_while_it_waits(env):
    core, svc, bridge, llm, clock = env
    await bridge.hear("lulu", "anyone")
    clock.at(5, lambda: svc.groups.on_message(KEY, bridge.owner("i got this one")))
    await done(svc)
    assert bridge.sent == [] and llm.messages.calls == []


async def test_owner_seen_when_the_chat_cant_be_read_back(env):
    core, svc, bridge, llm, clock = env

    async def sleep(s):
        bridge.blind = True
        await svc.groups.on_message(KEY, bridge.msg("me", "Dana", "i got this one"))
    svc._sleep = sleep
    await bridge.hear("lulu", "anyone")
    await done(svc)
    assert bridge.sent == [] and logged("aborted")[-1]["reason"] == "you replied yourself"


async def test_owner_typing_in_the_tab_stands_it_down(env):
    core, svc, bridge, llm, clock = env

    async def sleep(s):
        await svc.send_text(KEY, "on it")
    svc._sleep = sleep
    await bridge.hear("lulu", "anyone")
    await done(svc)
    assert bridge.sent == [(KEY, "on it")] and logged("aborted")[-1]["reason"] == "you replied yourself"


async def test_someone_elses_message_is_not_the_owner_replying(env):
    core, svc, bridge, llm, clock = env

    async def sleep(s):
        bridge.say("Danielle", "i can answer that")
    svc._sleep = sleep
    await bridge.hear("lulu", "anyone")
    await done(svc)
    assert logged("aborted") == [] and len(bridge.sent) == 1


async def test_connors_own_line_read_back_is_not_the_owner(env):
    """Read back before the send has returned, too: it must not look like the owner stepping in."""
    core, svc, bridge, llm, clock = env
    await bridge.hear("lulu", "anyone")
    await done(svc)
    m = bridge.convs[KEY][-1]
    await svc.groups.on_message(KEY, dict(m))
    assert store.group_recent(CH)[-1]["via"] == "auto"
    assert [e for e in core.of("persona.incoming") if e["author"] == "me"] == []


async def test_a_new_window_after_the_owner_spoke_gets_answered(env):
    """An older line of the owner's, read for the first time, isn't them stepping in now."""
    core, svc, bridge, llm, clock = env
    bridge.say("oakley", "before")
    bridge.owner("my earlier line")
    await bridge.hear("lulu", "after")
    await done(svc)
    assert len(bridge.sent) == 1 and logged("aborted") == []
    text = request_text(llm)
    assert "lulu: after" in text and text.index("New since ME") < text.index("lulu: after")
    assert text.index("oakley: before") < text.index("New since ME")


async def test_a_line_of_the_owners_found_in_the_first_read_doesnt_stop_what_came_after_it(env):
    """They spoke, someone answered them, and only then was the chat read. The reply is about
    what's new since that line, so that line isn't them stepping in on it."""
    core, svc, bridge, llm, clock = env
    await bridge.hear("lulu", "anyone")

    def later():
        bridge.owner("i got this one")
        bridge.say("oakley", "thanks then")

    async def happen():
        later()
    clock.at(5, happen)
    real = bridge.recent_messages

    async def slow_read(friend, limit=30):
        clock.t += 1                                 # a read takes time, so the line is seen after the start
        return await real(friend, limit)
    bridge.recent_messages = slow_read
    await done(svc)
    assert logged("aborted") == [] and len(bridge.sent) == 1
    text = request_text(llm)
    assert text.index("ME: i got this one") < text.index("New since ME") < text.index("oakley: thanks then")


async def test_first_look_at_a_group_sets_nothing_off(env):
    core, svc, bridge, llm, clock = env
    for i in range(5):
        bridge.say("lulu", f"old line about Dana {i}", ts=time.time() - 1000 + i)
    assert (await svc.groups.show(KEY))["ok"] is True
    await done(svc)
    assert llm.messages.calls == [] and len(store.group_recent(CH)) == 5


# ---------------------------------------------------------------------- who said what
async def test_only_the_owners_lines_are_marked_me(env):
    core, svc, bridge, llm, clock = env
    bridge.owner("mine")
    await bridge.hear("ME", "i am not the owner")
    await done(svc)
    text = request_text(llm)
    assert "ME: mine" in text and "ME (not ME): i am not the owner" in text


async def test_others_never_stored_as_the_owner(env):
    core, svc, bridge, llm, clock = env
    await bridge.hear("Danielle", "hello")
    await bridge.hear("lulu", "hi")
    rows = db.query_sync("SELECT author, name FROM persona_group_messages ORDER BY id")
    assert {(r["author"], r["name"]) for r in rows} == {("them", "Danielle"), ("them", "lulu")}


async def test_prompt_says_several_people_are_talking(env):
    core, svc, bridge, llm, clock = env
    await bridge.hear("lulu", "anyone")
    await done(svc)
    text = request_text(llm)
    assert "Several people are talking" in text and "several people talking" in text
    assert "ALWAYS write a reply" not in text and "Reply to the conversation, not just the last line" not in text


async def test_addressed_and_everything_are_told_apart(env):
    core, svc, bridge, llm, clock = env
    await bridge.hear("lulu", "Dana?")
    await done(svc)
    assert "as a whole" in request_text(llm)
    mode(core, "addressed")
    core.settings.update({"modules": {"discord": {"group_min_gap_s": 0}}})
    await bridge.hear("oakley", "Dana??")
    await done(svc)
    assert "answer them" in request_text(llm)


async def test_group_notes_and_a_short_note_for_members_who_are_friends(env):
    core, svc, bridge, llm, clock = env
    mode(core, "everything", notes="we talk about books here")
    long = "gaming buddy since school " + "x" * 200
    core.settings.update({"modules": {"discord": {"friends": [
        {"name": "lulu", "notes": long}, {"name": "tomfox", "notes": "not in this chat"}]}}})
    await bridge.hear("lulu", "anyone")
    await done(svc)
    text = request_text(llm)
    assert "we talk about books here" in text and "lulu: gaming buddy since school" in text
    assert "x" * 150 not in text and "not in this chat" not in text


# ---------------------------------------------------------------------- what stays out
async def test_nothing_from_a_group_reaches_the_style_store(env):
    core, svc, bridge, llm, clock = env
    await bridge.hear("lulu", "anyone")
    await done(svc)
    await svc.groups.read(KEY)
    await svc.groups.on_message(KEY, bridge.owner("my own group line"))
    assert db.query_sync("SELECT id FROM persona_messages") == []
    assert store.conversations() == {} and store.counts() == {}
    assert store.emoji_profile(max_age_s=0)["messages"] == 0


async def test_a_friends_private_chat_doesnt_reach_a_group_reply(env, monkeypatch):
    """Nothing is retrieved at all: not the examples, not the older moments, not the generated
    per-friend notes. The same words do reach a reply to that friend, so the check can fail."""
    core, svc, bridge, llm, clock = env
    from connor.modules.discord.persona import search
    secret, mine = "the surgery is on tuesday", "wont tell anyone about the surgery"
    rows = [("c1", "lulu", "them", secret, 1000.0, "1", "test"), ("c1", "lulu", "me", mine, 1010.0, "2", "test")]
    store.insert_messages(rows * 1 + [(f"c{i}", "lulu", "them", "surgery talk", 2000.0 + i, f"p{i}", "t") for i in range(3, 6)]
                          + [(f"c{i}", "lulu", "me", "ok", 2001.0 + i, f"q{i}", "t") for i in range(3, 6)])
    search.ensure_index(False)
    store.friend_notes_path("lulu").parent.mkdir(parents=True, exist_ok=True)
    store.friend_notes_path("lulu").write_text("lulu is worried about the surgery", encoding="utf-8")
    core.settings.update({"modules": {"discord": {"friends": [{"name": "lulu", "auto_reply": True}]}}})

    # the control: a reply to lulu herself carries all three
    await svc.generate(svc.find_friend("lulu"), [], {"text": "the surgery", "ts": time.time()})
    dm = request_text(llm)
    assert secret in dm and mine in dm and "lulu is worried about the surgery" in dm

    await bridge.hear("lulu", "anyone know about surgery on tuesday")
    await done(svc)
    text = request_text(llm)
    assert len(llm.messages.calls) == 2
    assert secret not in text and mine not in text and "worried" not in text


async def test_a_group_reply_builds_no_example_index(env, monkeypatch):
    core, svc, bridge, llm, clock = env

    def boom():
        raise AssertionError("a group reply touched the owner's DM examples")
    monkeypatch.setattr(svc, "_index_sync", boom)
    monkeypatch.setattr(svc, "_related", lambda *a: pytest.fail("a group reply searched the DMs"))
    await bridge.hear("lulu", "anyone")
    await done(svc)
    assert len(bridge.sent) == 1


async def test_a_group_reply_offers_no_cards(env):
    """A recent card is the owner's, and a room of people isn't who it was made for."""
    core, svc, bridge, llm, clock = env

    class Cards:
        async def recent(self, **kw):
            raise AssertionError("a group reply asked for cards")
    core.services["card_images"] = Cards()
    await bridge.hear("lulu", "anyone")
    await done(svc)
    assert len(bridge.sent) == 1 and "Recent Connor cards" not in request_text(llm)


async def test_the_group_keeps_its_own_profile(env, monkeypatch):
    core, svc, bridge, llm, clock = env
    from connor import personas
    seen = []
    real = personas.resolve

    def spy(surface, override="", settings=None, fallback="connor", detail=None, conversation=False):
        seen.append(override)
        return real(surface, override, settings, fallback, detail, conversation)
    monkeypatch.setattr(personas, "resolve", spy)
    mode(core, "everything", profile="night-clerk")
    await bridge.hear("lulu", "anyone")
    await done(svc)
    assert seen == ["night-clerk"]


async def test_an_auto_reply_friend_still_always_gets_a_reply_in_a_dm(env):
    """The group exception stays in the group."""
    core, svc, bridge, llm, clock = env
    llm.messages.responder = ["{\"messages\": [], \"confidence\": 0.5}", reply_json(["hey"], 0.9)]
    bridge.convs["tomfox"] = []
    bridge.add("tomfox", "them", "u there?")
    await svc._on_incoming("tomfox", dict(bridge.convs["tomfox"][-1]))
    await asyncio.gather(svc._tasks["tomfox"], return_exceptions=True)
    assert len(llm.messages.calls) == 2


# ---------------------------------------------------------------------- the Discord sub-tab
async def test_tab_send_goes_to_the_group_as_the_owner(env):
    core, svc, bridge, llm, clock = env
    r = await core.hub.handlers["discord.send_text"]({"friend": KEY, "text": "be there at 8"}, None)
    assert r["ok"] is True and bridge.sent == [(KEY, "be there at 8")] and llm.messages.calls == []
    ev = core.of("persona.sent")[-1]
    assert ev["friend"] == KEY and ev["via"] == "typed"
    await svc.groups.on_message(KEY, dict(bridge.convs[KEY][-1]))
    assert store.group_recent(CH)[-1]["via"] == "typed"
    assert [e for e in core.of("persona.incoming") if e["author"] == "me"] == []


@pytest.mark.parametrize("friend", ["tomfox", KEY])
async def test_tab_send_starts_the_client_when_its_off(env, friend):
    core, svc, bridge, llm, clock = env
    await core.hub.handlers["discord.send_text"]({"friend": friend, "text": "hello"}, None)
    assert bridge.started_with[0] is True and bridge.started_with[1] > 60


async def test_tab_send_that_fails_says_the_groups_name(env):
    core, svc, bridge, llm, clock = env
    bridge.fail_send = True
    r = await core.hub.handlers["discord.send_text"]({"friend": KEY, "text": "hello"}, None)
    assert r["ok"] is False and "book club" in r["error"] and CH not in r["error"]
    assert svc.groups._out.get(KEY) == []


async def test_group_in_the_conversation_list(env):
    core, svc, bridge, llm, clock = env
    known = bridge.known_groups()
    bridge.known_groups = lambda: [*known, {"id": "1500000000000000002", "name": "other", "configured": False}]
    conv = await svc.conversation_list()
    g = {c["friend"]: c for c in conv if c.get("group")}
    assert g[KEY]["label"] == "book club" and g[KEY]["id"] == f"discord:{KEY}" and g[KEY]["mode"] == "everything"
    assert list(g) == [KEY]                                # one seen in Discord but not added stays out
    assert g[KEY]["last_ts"] > 0                           # it stays listed before anything's been read
    assert all(c["label"] != KEY for c in conv)


async def test_a_logged_group_line_doesnt_add_a_second_conversation(env):
    core, svc, bridge, llm, clock = env
    await svc.send_text(KEY, "hi")
    conv = await svc.conversation_list()
    assert len([c for c in conv if c["friend"] == KEY]) == 1


async def test_group_history_shows_who_said_each_line(env):
    core, svc, bridge, llm, clock = env
    await bridge.hear("lulu", "one")
    await bridge.hear("oakley", "two")
    await svc.groups.on_message(KEY, bridge.owner("three"))
    items, more = await svc.history_items(KEY, 60, None)
    assert [(i["dir"], i["author"], i["messages"]) for i in items] == [
        ("in", "lulu", ["one"]), ("in", "oakley", ["two"]), ("out", "Dana", ["three"])]
    assert items[0]["conversation"] == f"discord:{KEY}" and more is False


async def test_group_history_pages_back(env):
    core, svc, bridge, llm, clock = env
    for i in range(5):
        await svc.groups.arrive(KEY, bridge.msg("them", "lulu", f"m{i}", ts=1000.0 + i), trigger=False)
    items, more = await svc.history_items(KEY, 3, None)
    assert [i["messages"][0] for i in items] == ["m2", "m3", "m4"] and more is True
    items, more = await svc.history_items(KEY, 3, items[0]["ts"])
    assert [i["messages"][0] for i in items] == ["m0", "m1"] and more is False


async def test_opening_a_group_with_the_client_off_reads_nothing(env):
    core, svc, bridge, llm, clock = env
    bridge.state = "off"
    bridge.say("lulu", "hi")
    r = await core.hub.handlers["discord.group.read"]({"friend": KEY}, None)
    assert r["ok"] is False and r["state"] == "off" and store.group_recent(CH) == []


async def test_the_log_names_the_group(env):
    core, svc, bridge, llm, clock = env
    await svc.send_text(KEY, "hi")
    r = await core.hub.handlers["persona.log"]({}, None)
    assert {x["friend"] for x in r["log"]} == {"book club"}


async def test_an_unnamed_group_gets_a_label(env):
    core, svc, bridge, llm, clock = env
    bridge.names[CH] = ""
    assert svc.groups.label(KEY) == "Group 0001"


async def test_generate_module_builds_group_lines():
    m = {"author": "them", "name": "a  b\nc", "text": "hi", "ts": 1000.0, "id": "1"}
    assert generate.group_who(m) == "a b c"
    assert generate.group_who({"author": "them", "name": ""}) == "someone"
    out = generate.build_group_content("g", [], [m], {}, None)
    assert "a b c: hi" in out and "New since ME last spoke:" in out and "Earlier" not in out


# ---------------------------------------------------------------------- which profile made a reply
def _group_voice(core, detail="card"):
    from connor.personas import store as pstore
    pid = pstore.create("Harbor Cook")["id"]
    pstore.write_user(pstore.card_path(pid), "WHO: Harbor Cook, a ship's cook\nLINES:\n- Sit down.")
    pstore.write_user(pstore.master_path(pid), "A longer master about the cook.")
    mode(core, "everything", profile=pid)
    core.settings.update({"persona": {"voice_send": {pid: detail}}})      # the voice's own setting, not the group's
    return pid


def _metas(action):
    rows = db.query_sync("SELECT meta FROM persona_log WHERE action=? ORDER BY id", (action,))
    return [json.loads(r["meta"]) if r["meta"] else None for r in rows]


@pytest.mark.parametrize("detail", ["card", "full"])
async def test_a_group_reply_records_its_profile_and_detail(env, detail):
    core, svc, bridge, llm, clock = env
    pid = _group_voice(core, detail)
    await bridge.hear("lulu", "did you finish the book")
    await done(svc)
    assert _metas("group_sent") == [{"profile": pid, "detail": detail}]


async def test_a_group_skip_records_its_profile_and_detail(env):
    core, svc, bridge, llm, clock = env
    pid = _group_voice(core)
    llm.messages.responder = lambda kw: reply_json([], 0.9)
    await bridge.hear("lulu", "did you finish the book")
    await done(svc)
    assert _metas("skipped") == [{"profile": pid, "detail": "card"}]


async def test_a_group_abort_records_its_profile_and_detail(env):
    core, svc, bridge, llm, clock = env
    pid = _group_voice(core)

    async def sleep(s):
        bridge.owner("typed by the owner")
    svc._sleep = sleep
    await bridge.hear("lulu", "did you finish the book")
    await done(svc)
    assert _metas("aborted") == [{"profile": pid, "detail": "card"}]


async def test_a_voice_in_a_group_is_trimmed_when_it_repeats_itself(env):
    core, svc, bridge, llm, clock = env
    _group_voice(core)
    for w in ("in", "out", "high", "low"):
        bridge.owner(f"Sailor. the tide is {w} \U0001F604")
    llm.messages.responder = lambda kw: reply_json(["Sailor. the tide is up \U0001F604"], 0.9)
    await bridge.hear("lulu", "how is the water")
    await done(svc)
    assert bridge.sent == [(KEY, "the tide is up")] and "must not" in request_text(llm)
