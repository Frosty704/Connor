"""Persona: real replies (which message, drafts, multi-message) and the per-DM prefix."""
import json

import pytest

from connor.db import db
from connor.modules.discord.persona import generate as G
from persona_helpers import FakeBridge, FakeLLM, core, isolated, make_service, settings  # noqa: F401

MSG_IDS = ["1000000000000000001", "1000000000000000002", "1000000000000000003"]


def raw(messages, **kw):
    return json.dumps({"messages": messages, "confidence": 0.9, "escalate": False, "reason": "casual", **kw})


class ReplyBridge(FakeBridge):
    """Records reply_to, adds the prefix the way the real bridge does, can fall back."""

    def __init__(self, prefixes=None):
        super().__init__()
        self.replies: list[str | None] = []
        self.prefixes = prefixes or {}
        self.last_reply: dict = {}
        self.fallback = ""

    async def send(self, friend, text, reply_to=None):
        from connor.modules.discord.common import apply_prefix
        self.replies.append(reply_to)
        self.last_reply = {"wanted": reply_to or "", "why": self.fallback}
        return await super().send(friend, apply_prefix(self.prefixes.get(friend), text))


def set_prefix(core, friend, prefix):
    fr = [dict(f.model_dump()) for f in core.settings.s.modules.section("discord").friends]
    for f in fr:
        if f["name"] == friend:
            f["prefix"] = prefix
    core.settings.update({"modules": {"discord": {"friends": fr}}})


def conversation(b, friend="tomfox"):
    for i, text in zip(MSG_IDS, ("the first topic", "a second topic", "what about now")):
        b.add(friend, "them", text, mid=i)


async def service(core, b, replies):
    svc = await make_service(core, b, FakeLLM(replies))
    return svc


def user_text(call):
    c = call["messages"][0]["content"]
    return c if isinstance(c, str) else c[-1]["text"]


# ------------------------------------------------------------------ the prompt
def test_targets_are_the_friends_live_messages_never_the_last():
    recent = [{"author": "them", "id": "1", "text": "a"}, {"author": "me", "id": "2", "text": "b"},
              {"author": "them", "id": "3", "text": "c", "local": True}, {"author": "them", "id": "4", "text": "d"},
              {"author": "them", "id": "5", "text": "newest"}]
    assert [m["id"] for m in G.reply_targets(recent).values()] == ["1", "4"]


def test_one_message_conversation_offers_no_target():
    assert G.reply_targets([{"author": "them", "id": "1", "text": "hi"}]) == {}


def test_targets_are_capped():
    recent = [{"author": "them", "id": str(i), "text": "x"} for i in range(30)]
    t = G.reply_targets(recent)
    assert len(t) == G.REPLY_TARGETS and list(t) == [str(i) for i in range(1, G.REPLY_TARGETS + 1)]


def test_only_targets_are_numbered_in_the_conversation():
    recent = [{"author": "them", "id": "1", "text": "older one", "name": "tom", "ts": 1.0},
              {"author": "me", "id": "2", "text": "mine", "ts": 2.0},
              {"author": "them", "id": "3", "text": "latest", "name": "tom", "ts": 3.0}]
    text = G.build_user_content("tom", recent, None, None, targets=G.reply_targets(recent))
    assert "#1 tom: older one" in text and text.count("#") == 1
    assert "ME: mine" in text and " tom: latest" in text


def test_prompt_cost_stays_tiny():
    """Characters are the check here: the numbered lines are the only per-request cost."""
    recent = [{"author": "them", "id": str(i), "text": "x", "name": "t", "ts": 1.0} for i in range(40)]
    plain = G.build_user_content("t", recent, None, None)
    tagged = G.build_user_content("t", recent, None, None, targets=G.reply_targets(recent))
    assert len(tagged) - len(plain) == G.REPLY_TARGETS * 3
    rule = G.SYSTEM_RULES[G.SYSTEM_RULES.index('"reply_to" ='):G.SYSTEM_RULES.index('"gif" = exact')]
    assert len(rule) < 160


def test_normalize_reads_the_target():
    assert G.normalize({"messages": ["x"], "reply_to": "#3"}).reply_to == "3"
    assert G.normalize({"messages": ["x"], "reply_to": 3}).reply_to == "3"
    assert G.normalize({"messages": ["x"], "reply_to": True}).reply_to == ""
    assert G.normalize({"messages": ["x"]}).reply_to == ""


# ------------------------------------------------------------------ choosing the target
async def test_target_becomes_the_real_message_id(core):
    b = ReplyBridge()
    conversation(b)
    svc = await service(core, b, [raw(["about that"], reply_to="1")])
    r = await svc.generate(svc.find_friend("tomfox"), await svc._recent("tomfox", None), None)
    assert r.reply_to == MSG_IDS[0] and r.reply_preview == "the first topic"
    assert "#1 tomfox: the first topic" in user_text(svc.llm_client.messages.calls[0])


async def test_invented_target_is_dropped(core):
    b = ReplyBridge()
    conversation(b)
    svc = await service(core, b, [raw(["about that"], reply_to="99")])
    r = await svc.generate(svc.find_friend("tomfox"), await svc._recent("tomfox", None), None)
    assert r.reply_to == "" and r.reply_preview == "" and r.messages == ["about that"]
    assert any("not in this DM" in g for g in r.guards)


async def test_real_id_written_by_the_model_is_dropped_too(core):
    """Only the #numbers it was given count: a friend's message could spell out any id."""
    b = ReplyBridge()
    conversation(b)
    svc = await service(core, b, [raw(["about that"], reply_to=MSG_IDS[0])])
    r = await svc.generate(svc.find_friend("tomfox"), await svc._recent("tomfox", None), None)
    assert r.reply_to == ""


async def test_stored_history_is_never_a_target(core):
    from connor.modules.discord.persona import store
    store.insert_messages([("c", "tomfox", "them", "old stored one", 1_700_000_000.0, "5555", "import")])
    b = ReplyBridge()
    b.add("tomfox", "them", "live", mid=MSG_IDS[0], ts=1_800_000_000.0)
    b.add("tomfox", "them", "newest", mid=MSG_IDS[1], ts=1_800_000_001.0)
    svc = await service(core, b, [raw(["x"], reply_to="1")])
    recent = await svc._recent("tomfox", None)
    assert [m["id"] for m in G.reply_targets(recent).values()] == [MSG_IDS[0]]


async def test_reply_with_nothing_but_a_gif_has_no_target(core):
    b = ReplyBridge()
    conversation(b)
    svc = await service(core, b, [raw([], reply_to="1", gif="cat dance")])
    svc._favorite_gifs = _favs
    r = await svc.generate(svc.find_friend("tomfox"), await svc._recent("tomfox", None), None)
    assert r.messages == ["[GIF: cat-dance]"] and r.reply_to == ""


async def _favs():
    return [{"slug": "cat-dance", "title": "cat dance", "url": None}]


# ------------------------------------------------------------------ sending
async def test_auto_reply_answers_the_chosen_message(core):
    b = ReplyBridge()
    conversation(b)
    svc = await service(core, b, [raw(["about that"], reply_to="1")])
    await svc._handle(svc.find_friend("tomfox"), {"text": "what about now", "id": MSG_IDS[2], "ts": b.convs["tomfox"][-1]["ts"]})
    assert b.sent == [("tomfox", "about that")] and b.replies == [MSG_IDS[0]]


async def test_only_the_first_message_of_several_is_the_reply(core):
    b = ReplyBridge()
    svc = await service(core, b, [])
    assert await svc._send_all("tomfox", ["one", "two", "three"], reply_to=MSG_IDS[0]) == 3
    assert b.replies == [MSG_IDS[0], None, None]


async def test_plain_reply_doesnt_touch_older_bridges(core):
    class Old(FakeBridge):
        async def send(self, friend, text):          # no reply_to parameter
            return await super().send(friend, text)
    b = Old()
    svc = await service(core, b, [])
    assert await svc._send_all("tomfox", ["one"]) == 1


async def test_fallback_shows_in_the_log(core):
    b = ReplyBridge()
    b.fallback = "that message isn't in this chat"
    svc = await service(core, b, [])
    await svc._send_all("tomfox", ["one"], reply_to=MSG_IDS[0])
    rows = await db.query("SELECT reason FROM persona_log WHERE action='reply_fallback'")
    assert rows and "isn't in this chat" in rows[0]["reason"]


# ------------------------------------------------------------------ drafts
async def draft(svc, b, friend="lulu", **kw):
    conversation(b, friend)
    f = svc.find_friend(friend)
    return await svc.make_draft(f, {"text": "what about now"}, G.Reply(["about that", "and this"], 0.9, False, "x",
                                                                       **kw), "x", ask=False)


async def test_draft_shows_and_keeps_what_it_replies_to(core):
    b = ReplyBridge()
    svc = await service(core, b, [])
    d = await draft(svc, b, reply_to=MSG_IDS[0], reply_preview="the first topic")
    assert d["reply_preview"] == "the first topic" and core.cards("discord_draft")[-1]["reply_to"] == MSG_IDS[0]
    assert (await svc.list_drafts())[0]["reply_preview"] == "the first topic"
    await svc.approve(d["draft_id"])
    assert b.replies == [MSG_IDS[0], None]


async def test_edited_draft_keeps_the_reply(core):
    b = ReplyBridge()
    svc = await service(core, b, [])
    d = await draft(svc, b, reply_to=MSG_IDS[0], reply_preview="x")
    await svc.approve(d["draft_id"], ["changed"])
    assert b.sent[-1] == ("lulu", "changed") and b.replies == [MSG_IDS[0]]


async def test_failed_send_keeps_the_reply_for_the_retry(core):
    b = ReplyBridge()
    svc = await service(core, b, [])
    d = await draft(svc, b, reply_to=MSG_IDS[0], reply_preview="x")
    b.fail_send = True
    with pytest.raises(RuntimeError):
        await svc.approve(d["draft_id"])
    b.fail_send = False
    await svc.approve(d["draft_id"])
    assert b.replies[-2:] == [MSG_IDS[0], None]


async def test_partly_sent_draft_doesnt_reply_twice(core):
    b = ReplyBridge()
    svc = await service(core, b, [])
    d = await draft(svc, b, reply_to=MSG_IDS[0], reply_preview="x")
    real = b.send

    async def fail_second(friend, text, reply_to=None):
        if text == "and this" and not b.ok_now:
            return False
        return await real(friend, text, reply_to=reply_to)
    b.ok_now = False
    b.send = fail_second
    with pytest.raises(RuntimeError):
        await svc.approve(d["draft_id"])
    b.ok_now = True
    await svc.approve(d["draft_id"])
    assert b.replies == [MSG_IDS[0], None]
    assert (await svc._get_draft(d["draft_id"]))["reply_to"] == ""


async def test_old_drafts_table_gains_the_columns(core):
    from connor.modules.discord.persona import store
    await db.execute("ALTER TABLE persona_drafts DROP COLUMN reply_preview")
    store.ensure_schema()
    assert "reply_preview" in {r["name"] for r in db.query_sync("PRAGMA table_info(persona_drafts)")}


# ------------------------------------------------------------------ prefix
async def test_draft_card_shows_what_would_go_out_and_edit_keeps_the_words(core):
    set_prefix(core, "lulu", "[bot]")
    b = ReplyBridge({"lulu": "[bot]"})
    svc = await service(core, b, [])
    d = await draft(svc, b)
    card = core.cards("discord_draft")[-1]
    assert card["outgoing"] == ["[bot] about that", "[bot] and this"]
    assert card["messages"] == ["about that", "and this"]
    assert (await svc.list_drafts())[0]["outgoing"] == card["outgoing"]
    await svc.approve(d["draft_id"])
    assert [t for _, t in b.sent] == card["outgoing"]


async def test_prefix_typed_into_an_edit_isnt_doubled(core):
    set_prefix(core, "lulu", "[bot]")
    b = ReplyBridge({"lulu": "[bot]"})
    svc = await service(core, b, [])
    d = await draft(svc, b)
    await svc.approve(d["draft_id"], ["[bot] typed it myself"])
    assert b.sent[-1] == ("lulu", "[bot] typed it myself")


async def test_what_was_sent_is_what_the_log_shows(core):
    set_prefix(core, "tomfox", "[bot]")
    b = ReplyBridge({"tomfox": "[bot]"})
    b.add("tomfox", "them", "hello", mid=MSG_IDS[0])
    svc = await service(core, b, [raw(["hey"])])
    await svc._handle(svc.find_friend("tomfox"), {"text": "hello", "id": MSG_IDS[0], "ts": b.convs["tomfox"][-1]["ts"]})
    assert b.sent == [("tomfox", "[bot] hey")]
    assert core.cards("discord_autoreply")[-1]["messages"] == ["[bot] hey"]
    row = (await db.query("SELECT messages FROM persona_log WHERE action='auto_sent'"))[0]
    assert json.loads(row["messages"]) == ["[bot] hey"]


async def test_model_never_sees_the_prefix_as_its_style(core):
    from connor.modules.discord.persona import store
    set_prefix(core, "tomfox", "[bot]")
    b = ReplyBridge({"tomfox": "[bot]"})
    b.add("tomfox", "me", "[bot] sounds good", mid="7001")
    b.add("tomfox", "them", "ok then", mid="7002")
    svc = await service(core, b, [raw(["sure"])])
    recent = await svc._recent("tomfox", None)
    assert [m["text"] for m in recent if m["author"] == "me"] == ["sounds good"]
    r = await svc.generate(svc.find_friend("tomfox"), recent, None)
    assert r.messages == ["sure"]
    assert "[bot]" not in user_text(svc.llm_client.messages.calls[0])
    stored = db.query_sync("SELECT text FROM persona_messages WHERE msg_id='7001'")
    assert stored[0]["text"] == "sounds good"
    assert store.recent_for_friend("tomfox", 5)[0]["text"] == "sounds good"


async def test_stored_messages_with_the_prefix_are_read_back_without_it(core):
    from connor.modules.discord.persona import store
    set_prefix(core, "tomfox", "[bot]")
    store.insert_messages([("c", "tomfox", "me", "[bot] from before", 1_700_000_000.0, "8001", "bridge"),
                           ("c", "tomfox", "them", "[bot] their words", 1_700_000_001.0, "8002", "bridge")])
    b = ReplyBridge()
    svc = await service(core, b, [])
    recent = await svc._recent("tomfox", None)
    assert [m["text"] for m in recent] == ["from before", "[bot] their words"]
    words = [t for p in svc._index_sync().pairs for t in p.reply]
    assert words == ["from before"]


async def test_own_prefixed_message_isnt_taken_for_the_user_stepping_in(core):
    """The DM reads back with the prefix on it: Connor's own message must still look like Connor's."""
    set_prefix(core, "tomfox", "[bot]")
    b = ReplyBridge({"tomfox": "[bot]"})
    b.add("tomfox", "them", "hello", mid=MSG_IDS[0])
    svc = await service(core, b, [])
    await svc._send_all("tomfox", ["hey there"])
    latest = await svc._recent("tomfox", None)
    mine = [m for m in latest if m["author"] == "me"][-1]
    assert mine["text"] == "hey there" and svc._sent_by_connor("tomfox", mine)
