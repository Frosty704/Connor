"""Group DMs through the bridge, on the fake client: navigated and verified by channel ID, never by
name, and only opened by a poll when they're set up, because opening one marks it read everywhere."""
import asyncio
import time
from types import SimpleNamespace as NS

import pytest

from connor.hub import Hub
from connor.modules.discord.bridge import client as C
from connor.modules.discord.bridge import service
from connor.modules.discord.common import group_id, group_key, is_group, match_groups
from connor.modules.discord.settings import DiscordGroup, DiscordSettings, channel_id_of
from connor.modules.discord.tools import send as D
from bridge_fakes import T0, FakeBackend, FakeDiscord, Msg, settings_ns

BOOK = "1500000000000000001"
KEY = group_key(BOOK)


def fake(unread=0):
    f = FakeDiscord()
    f.add_dm("tomfox", "tomfox", [Msg("tomfox", "hi", T0)])
    f.add_dm("book club", msgs=[Msg("Sammy", "added someone", T0, system=True),
                                Msg("lulu", "who has the book", T0 + 1), Msg("oakley", "not me", T0 + 2),
                                Msg("Sammy", "i do", T0 + 3), Msg("Sammy", "page 40", T0 + 4)],
             group=True, channel=BOOK, unread=unread)
    return f


def ui(f):
    u = C.DiscordUI(FakeBackend(f), typing_cps=1000.0)
    u.root()
    return u


def make_core(groups=(), poll=0.05, **kw):
    disc = NS(bridge="off", friends=[NS(name="tomfox", aliases=[], user_id="", prefix="")],
              groups=[NS(id=g, name="book club", prefix=kw.pop("prefix", "")) for g in groups],
              bridge_poll_s=poll, bridge_typing_cps=1000.0, bridge_park_after_s=120.0, send_enabled=True, **kw)
    return NS(hub=Hub(), settings=settings_ns(disc))


async def started(core, f):
    core.hub.bind_loop(asyncio.get_running_loop())
    b = service.DiscordBridge(core, make_backend=lambda: FakeBackend(f), launcher=lambda d, fl: None)
    b.media_dir = None
    await b.start_bridge()
    b._last_send = -100.0
    return b


async def until(pred, timeout=3.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        await asyncio.sleep(0.02)
    return False


def own(f, dm="book club"):
    return [m.text for m in f.dm(dm).msgs if m.author == "Sammy" and not m.system]


# ---------------------------------------------------------------------- reading the list and the chat
def test_the_list_gives_a_groups_channel_id():
    f = fake()
    e = next(x for x in C.dm_entries(f.build()) if x.group)
    assert (e.display, e.channel) == ("book club", BOOK)


@pytest.mark.parametrize("text, want", [
    (f"https://discord.com/channels/@me/{BOOK}", BOOK), (BOOK, BOOK), (f" {BOOK}\n", BOOK),
    ("book club", ""), ("12345", ""), ("", ""), (None, "")])
def test_channel_id_of(text, want):
    assert channel_id_of(text) == want


def test_keys():
    assert group_id(KEY) == BOOK and is_group(KEY)
    assert group_id("tomfox") == "" and not is_group("group:name") and not is_group(None)


def test_authors_and_system_lines():
    """A system line has no author and must not hand its place to whoever wrote before it."""
    f = fake()
    f.open("book club")
    u = ui(f)
    msgs = C.parse_messages(f.build(), u.me)
    assert [(m["author"], m["name"], m["text"]) for m in msgs] == [
        ("them", "lulu", "who has the book"), ("them", "oakley", "not me"),
        ("me", "Sammy", "i do"), ("me", "Sammy", "page 40")]


def test_a_system_line_does_not_pass_the_owners_name_on():
    f = FakeDiscord()
    f.add_dm("g", msgs=[Msg("Sammy", "mine", T0), Msg("", "someone left the group", T0 + 1, system=True)],
             group=True, channel=BOOK)
    f.open("g")
    msgs = C.parse_messages(f.build(), ui(f).me)
    assert [(m["author"], m["text"]) for m in msgs] == [("me", "mine")]


def test_a_continuation_after_someone_else_keeps_its_own_author():
    f = FakeDiscord()
    f.add_dm("g", msgs=[Msg("lulu", "one", T0), Msg("lulu", "two", T0 + 1), Msg("oakley", "three", T0 + 2),
                        Msg("oakley", "four", T0 + 3)], group=True, channel=BOOK)
    f.open("g")
    msgs = C.parse_messages(f.build(), ui(f).me)
    assert [m["name"] for m in msgs] == ["lulu", "lulu", "oakley", "oakley"]


def test_a_message_still_going_out_is_not_read():
    """Its id is a stand-in for about 0.3 s. Stored then, it would come back as a second message."""
    f = fake()
    f.dm("book club").msgs.append(Msg("Sammy", "on its way", T0 + 9, "1500000000000000999", sending=True))
    f.open("book club")
    u = ui(f)
    parsed = C.parse_messages(f.build(), u.me)
    assert parsed[-1]["sending"] is True
    assert [m["text"] for m in u.read(KEY)][-1] == "page 40"


def test_the_poll_skips_a_message_still_going_out():
    async def go():
        core = make_core(groups=[BOOK])
        f = fake()
        got = []

        async def cb(k, m):
            got.append(m["text"])
        b = await started(core, f)
        b.on_incoming(cb)
        try:
            await b.recent_messages(KEY)
            f.dm("book club").msgs.append(Msg("Sammy", "on its way", T0 + 9, "2500000000000000000", sending=True))
            await asyncio.sleep(0.2)
            assert got == []
            m = f.dm("book club").msgs[-1]
            m.sending, m.id = False, "2500000000000000001"          # landed, under its real id
            assert await until(lambda: got == ["on its way"])
        finally:
            await b.stop_bridge()
    asyncio.run(go())


def test_a_reply_says_whose_message_it_answers():
    f = fake()
    u = ui(f)
    target = next(m for m in f.dm("book club").msgs if m.text == "i do")
    f.dm("book club").msgs.append(Msg("lulu", "really", T0 + 9, "2500000000000000002", reply_to=target.id))
    f.open("book club")
    m = C.parse_messages(f.build(), u.me)[-1]
    assert (m["reply_to"], m["reply_to_name"]) == (target.id, "Sammy") and m["name"] == "lulu"


# ---------------------------------------------------------------------- opening by ID
def test_opens_by_channel_id():
    f = fake()
    u = ui(f)
    assert u.open_dm(KEY) == "book club"
    assert f.channel == "book club" and u.current_dm() == "book club" and u.current_key() == KEY


def test_a_name_never_opens_a_group():
    f = fake()
    u = ui(f)
    assert u.open_dm("book club") is None
    assert f.channel is None


def test_a_group_with_a_friends_name_is_not_their_dm():
    f = FakeDiscord()
    f.add_dm("tomfox", group=True, channel=BOOK)
    f.add_dm("tomfox ", "tomfox")
    u = ui(f)
    assert u.open_dm(KEY) == "tomfox"
    assert u.open_dm("tomfox") == "tomfox "                  # the DM, not the group that shares its name
    assert not f.dm("tomfox ").group


def test_an_open_group_called_at_name_is_not_taken_for_the_dm():
    """Its title reads like the DM's, so the ID has to tell them apart."""
    f = FakeDiscord()
    f.add_dm("@tomfox", msgs=[Msg("lulu", "hi", T0)], group=True, channel=BOOK)
    f.add_dm("tomfox", "tomfox", [Msg("tomfox", "yo", T0)])
    f.open("@tomfox")
    u = ui(f)
    assert u.open_dm("tomfox") == "tomfox"
    assert f.channel == "tomfox"


def test_a_group_down_the_list_is_found_by_walking_it():
    f = fake()
    f.list_hidden = {"book club"}
    f.dm_list_scrolls = True
    u = ui(f)
    assert u.open_dm(KEY) == "book club"


def test_a_group_nowhere_in_the_list_fails_and_the_list_goes_back_up():
    f = fake()
    f.dms = [d for d in f.dms if not d.group]
    f.dm_list_scrolls = True
    u = ui(f)
    assert u.open_dm(KEY) is None
    assert "no group" in u.last_error and f.dm_list_pct == 0.0


def test_going_home_and_back():
    f = fake()
    u = ui(f)
    u.open_dm(KEY)
    assert u.go_home() and f.channel is None and u.current_key() is None
    assert u.open_dm(KEY) == "book club"


# ---------------------------------------------------------------------- sending
def test_send_goes_to_the_group():
    f = fake()
    u = ui(f)
    assert u.send(KEY, "be there at 8") is True
    assert u.last_send_status == "confirmed" and own(f)[-1] == "be there at 8"


def test_send_stops_when_another_chat_took_over():
    """Nothing goes out unless the chat on screen has the group's own ID."""
    f = fake()
    u = ui(f)
    assert u.ready_dm(KEY) == "book club"
    f.open("tomfox")
    assert u._compose("book club") is None
    assert u.current_dm() == "tomfox"
    before = f.sent_enter()
    u2 = C.DiscordUI(FakeBackend(f), typing_cps=1000.0)
    u2.root()
    u2._group = (BOOK, "book club")
    assert u2._type_and_send("book club", "wrong chat", 0.5, "") is False
    assert f.sent_enter() == before and [m.text for m in f.dm("tomfox").msgs] == ["hi"]


def test_reply_in_a_group_checks_the_author_of_the_right_message():
    f = fake()
    u = ui(f)
    target = next(m for m in f.dm("book club").msgs if m.text == "not me")
    assert u.send(KEY, "are you sure", reply_to=target.id) is True
    assert u.last_reply["opened"] and u.last_reply["verified"] and not u.last_reply["why"]
    assert f.dm("book club").msgs[-1].reply_to == target.id


# ---------------------------------------------------------------------- polling
def test_a_poll_leaves_a_group_that_isnt_set_up_unread():
    async def go():
        core = make_core()
        f = fake(unread=2)
        got = []
        b = await started(core, f)
        b.on_incoming(lambda k, m: got.append((k, m)) or asyncio.sleep(0))
        try:
            await asyncio.sleep(0.3)
            assert f.dm("book club").unread == 2 and f.opens == 0 and got == []
        finally:
            await b.stop_bridge()
    asyncio.run(go())


def test_bridge_watch_all_is_about_dms_and_leaves_groups_alone():
    async def go():
        core = make_core(bridge_watch_all=True)
        f = fake(unread=2)
        b = await started(core, f)
        try:
            await asyncio.sleep(0.3)
            assert f.dm("book club").unread == 2
        finally:
            await b.stop_bridge()
    asyncio.run(go())


def test_a_watched_group_is_read_with_each_author():
    async def go():
        core = make_core(groups=[BOOK])
        f = fake()
        got = []

        async def cb(k, m):
            got.append((k, m))
        b = await started(core, f)
        b.on_incoming(cb)
        try:
            f.incoming("book club", "anyone here", author="lulu")
            f.incoming("book club", "yes", author="oakley")
            assert await until(lambda: got)         # a first look reports the newest, the rest is read later
            assert got == [(KEY, got[0][1])] and (got[0][1]["author"], got[0][1]["name"]) == ("them", "oakley")
            f.incoming("book club", "great", author="lulu")
            assert await until(lambda: len(got) == 2)
            assert (got[1][0], got[1][1]["name"], got[1][1]["text"]) == (KEY, "lulu", "great")
            assert f.channel == "book club"
        finally:
            await b.stop_bridge()
    asyncio.run(go())


def test_an_open_group_reports_the_owners_lines_too():
    """The owner writing in their own client has to reach the persona, so it can stand down."""
    async def go():
        core = make_core(groups=[BOOK])
        f = fake()
        got = []

        async def cb(k, m):
            got.append((k, m["author"], m["text"]))
        b = await started(core, f)
        b.on_incoming(cb)
        try:
            await b.recent_messages(KEY)
            f.incoming("book club", "hello from my phone", author="Sammy")
            f.incoming("book club", "hi", author="lulu")
            assert await until(lambda: len(got) >= 2)
            assert (KEY, "me", "hello from my phone") in got and (KEY, "them", "hi") in got
        finally:
            await b.stop_bridge()
    asyncio.run(go())


def test_a_dm_still_reports_only_the_friend():
    async def go():
        core = make_core()
        f = fake()
        got = []

        async def cb(k, m):
            got.append(m["text"])
        b = await started(core, f)
        b.on_incoming(cb)
        try:
            await b.recent_messages("tomfox")
            f.incoming("tomfox", "mine", author="Sammy")
            f.incoming("tomfox", "theirs")
            assert await until(lambda: got)
            await asyncio.sleep(0.15)
            assert got == ["theirs"]
        finally:
            await b.stop_bridge()
    asyncio.run(go())


def test_seen_groups_are_listed_by_id_and_a_rename_is_followed():
    async def go():
        core = make_core()
        f = fake()
        b = await started(core, f)
        try:
            assert await until(lambda: b.known_groups())
            assert b.known_groups() == [{"id": BOOK, "name": "book club", "configured": False}]
            f.dm("book club").display = "the book club"
            assert await until(lambda: b.known_groups()[0]["name"] == "the book club")
        finally:
            await b.stop_bridge()
    asyncio.run(go())


def test_a_fake_client_never_touches_the_real_groups_cache():
    async def go():
        core = make_core()
        b = await started(core, fake())
        try:
            assert b.groups_path is None
        finally:
            await b.stop_bridge()
    asyncio.run(go())


def test_the_groups_cache_survives_a_restart(tmp_path):
    async def go():
        core = make_core()
        f = fake()
        b = await started(core, f)
        try:
            b.groups_path = tmp_path / "g.json"
            b._groups_seen = {}
            assert await until(lambda: b.groups_path.exists())
            assert b._read_groups() == {BOOK: "book club"}
        finally:
            await b.stop_bridge()
    asyncio.run(go())


def test_prefix_goes_on_a_groups_text_and_not_a_dms():
    async def go():
        core = make_core(groups=[BOOK], prefix="[bot]")
        f = fake()
        b = await started(core, f)
        try:
            assert await b.send(KEY, "hello")
            assert own(f)[-1] == "[bot] hello"
            assert await b.send("tomfox", "hello")
            assert [m.text for m in f.dm("tomfox").msgs][-1] == "hello"
        finally:
            await b.stop_bridge()
    asyncio.run(go())


# ---------------------------------------------------------------------- settings
def test_settings_keep_one_entry_per_channel_and_take_a_link():
    s = DiscordSettings(groups=[{"id": f"https://discord.com/channels/@me/{BOOK}", "name": "a"},
                                {"id": BOOK, "name": "b"}, {"id": "not a channel"}])
    assert [(g.id, g.name) for g in s.groups] == [(BOOK, "a")]


def test_a_groups_mode_is_off_until_it_is_set():
    assert DiscordGroup(id=BOOK).mode == "off"
    with pytest.raises(ValueError):
        DiscordGroup(id=BOOK, mode="sometimes")


def test_a_groups_prefix_is_cleaned_like_a_friends():
    assert DiscordGroup(id=BOOK, prefix="/ [connor]  x").prefix == "[connor] x"


# ---------------------------------------------------------------------- the send tool
class Ctx:
    def __init__(self, bridge, core):
        self.settings = NS(modules=NS(discord=core.settings.s.modules.section("discord")))
        self._bridge, self.details = bridge, []

    def service(self, name):
        return self._bridge if name == "discord_bridge" else None

    async def confirm(self, title, detail="", kind="generic", auto_approve_s=None, spoken=None):
        self.details.append(detail)
        return True


def said_by(result) -> str:
    return " ".join(str(c.get("text", "")) for c in result.blocks)


def tool_env(go):
    async def wrapped():
        core = make_core(poll=30.0)
        core.settings.s.modules.discord.friends[0].prefix = ""
        f = fake()
        b = await started(core, f)
        b._groups_seen = {BOOK: "book club", "1500000000000000002": "other"}
        try:
            await go(b, f, Ctx(b, core))
        finally:
            await b.stop_bridge()
    asyncio.run(wrapped())


@pytest.mark.parametrize("said", ["book club", "Book Club", "the book club group", "book club gc"])
def test_tool_sends_to_a_group_by_name(said):
    async def go(b, f, ctx):
        r = await D.discord_send_message(ctx, said, "see you there")
        assert "group book club" in said_by(r) and own(f)[-1] == "see you there"
        assert ctx.details[-1].startswith("To: the group book club")
    tool_env(go)


def test_tool_a_friend_of_that_name_wins():
    async def go(b, f, ctx):
        b._groups_seen[BOOK] = "tomfox"
        r = await D.discord_send_message(ctx, "tomfox", "for the dm")
        assert "@tomfox" in said_by(r) and f.dm("tomfox").msgs[-1].text == "for the dm"
    tool_env(go)


def test_tool_never_guesses_between_groups_with_the_same_name():
    async def go(b, f, ctx):
        b._groups_seen["1500000000000000002"] = "book club"
        r = await D.discord_send_message(ctx, "book club", "hi all")
        assert "0001" in said_by(r) and "0002" in said_by(r) and ctx.details == [] and "hi all" not in own(f)
    tool_env(go)


def test_match_groups():
    g = [{"id": "1", "name": "Book Club"}, {"id": "2", "name": "lulu, tomfox, oakley"}, {"id": "3", "name": "work"}]
    assert [x["id"] for x in match_groups(g, "book club")] == ["1"]
    assert [x["id"] for x in match_groups(g, "the book club chat")] == []
    assert [x["id"] for x in match_groups(g, "our book club group chat")] == ["1"]
    assert [x["id"] for x in match_groups(g, "lulu tomfox oakley")] == ["2"]
    assert match_groups(g, "") == [] and match_groups(g, "garden") == []
