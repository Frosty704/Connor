"""Replies and the per-DM prefix through the real DiscordBridge service and the send tool, on the
fake client: the prefix is added in exactly one place, and every path that sends text goes there."""
import asyncio
from types import SimpleNamespace as NS

from PIL import Image

from connor.hub import Hub
from connor.modules.discord.bridge import service
from connor.modules.discord.bridge.client import MAX_LEN
from connor.modules.discord.tools import send as D
from bridge_fakes import T0, FakeBackend, FakeDiscord, Msg, settings_ns


def make_core(prefix="[bot]"):
    disc = NS(bridge="off", friends=[NS(name="tomfox", aliases=["Tommy"], user_id="", prefix=prefix),
                                     NS(name="LuLu", aliases=[], user_id="", prefix="")],
              bridge_poll_s=30.0, bridge_typing_cps=1000.0, bridge_park_after_s=120.0,
              send_enabled=True)
    return NS(hub=Hub(), settings=settings_ns(disc))


def make_fake():
    f = FakeDiscord()
    f.add_dm("tomfox", "tomfox", [Msg("tomfox", "older topic", T0), Msg("tomfox", "newer topic", T0 + 1)])
    f.add_dm("LuLu", "luluuser1", [Msg("LuLu", "hi", T0 + 500)])
    return f


async def started(core, f):
    core.hub.bind_loop(asyncio.get_running_loop())
    b = service.DiscordBridge(core, make_backend=lambda: FakeBackend(f), launcher=lambda d, fl: None)
    b.media_dir = None
    await b.start_bridge()
    b._last_send = -100.0                # no pacing gap in tests
    return b


def run(go):
    async def wrapped():
        core, f = make_core(), make_fake()
        b = await started(core, f)
        try:
            await go(b, f, core)
        finally:
            await b.stop_bridge()
    asyncio.run(wrapped())


def texts(f, dm="tomfox"):
    return [m.text for m in f.dm(dm).msgs if m.author == "Sammy"]


class Ctx:
    def __init__(self, bridge, core):
        disc = core.settings.s.modules.section("discord")
        self.settings = NS(modules=NS(discord=disc))
        self._bridge, self.details = bridge, []

    def service(self, name):
        return self._bridge if name == "discord_bridge" else None

    async def confirm(self, title, detail="", kind="generic", auto_approve_s=None, spoken=None):
        self.details.append(detail)
        return True


def test_send_adds_the_friends_prefix():
    async def go(b, f, core):
        assert await b.send("tomfox", "hello")
        assert texts(f) == ["[bot] hello"]
    run(go)


def test_alias_gets_the_prefix_and_other_dms_dont():
    async def go(b, f, core):
        assert b.outgoing("Tommy", "hello") == "[bot] hello"
        assert await b.send("LuLu", "hello")
        assert texts(f, "LuLu") == ["hello"]
    run(go)


def test_blank_prefix_changes_nothing():
    async def go(b, f, core):
        core.settings.s.modules.section("discord").friends[0].prefix = ""
        assert await b.send("tomfox", "hello")
        assert texts(f) == ["hello"]
    run(go)


def test_gif_url_goes_out_bare_and_still_verifies():
    async def go(b, f, core):
        url = "https://tenor.com/view/cat-dance-gif-123"
        assert await b.send("tomfox", url)
        assert texts(f) == [url] and b.last_send_status == "confirmed"
    run(go)


def test_prefix_cant_push_a_message_past_discords_limit():
    async def go(b, f, core):
        assert not await b.send("tomfox", "x" * MAX_LEN)
        assert texts(f) == [] and f.compose == ""
        assert await b.send("tomfox", "x" * (MAX_LEN - len("[bot] ")))
        assert len(texts(f)[0]) == MAX_LEN
    run(go)


def test_image_caption_gets_the_prefix_and_no_caption_stays_none(tmp_path):
    p = tmp_path / "a.png"
    Image.new("RGB", (4, 4)).save(p)

    async def go(b, f, core):
        assert await b.send_image("tomfox", str(p), "look")
        assert f.sent_images[-1][1] == "[bot] look"
        b._last_send = -100.0
        assert await b.send_image("tomfox", str(p))
        assert f.sent_images[-1][1] == ""
    run(go)


def test_reply_and_prefix_together():
    async def go(b, f, core):
        t = f.dm("tomfox").msgs[0].id
        assert await b.send("tomfox", "about that", reply_to=t)
        m = f.dm("tomfox").msgs[-1]
        assert m.text == "[bot] about that" and m.reply_to == t
        assert b.last_reply == {"wanted": t, "opened": True, "verified": True, "why": ""}
    run(go)


def test_failed_start_leaves_no_old_reply_status():
    async def go(b, f, core):
        await b.send("tomfox", "first", reply_to="123456789012345678")
        assert b.last_reply["why"]
        await b.stop_bridge()
        await b.send("tomfox", "second")
        assert b.last_reply == {}
    run(go)


def test_hub_command_sends_and_reports_the_reply():
    async def go(b, f, core):
        t = f.dm("tomfox").msgs[0].id
        cmd = core.hub.handlers["discord_bridge.send"]
        r = await cmd({"friend": "tomfox", "text": "about that", "reply_to": t}, None)
        assert r["ok"] and r["status"] == "confirmed" and r["reply"]["verified"]
        assert (await cmd({"friend": "tomfox"}, None))["ok"] is False
    run(go)


def test_tool_shows_the_prefix_and_replies_to_the_words_given():
    async def go(b, f, core):
        ctx = Ctx(b, core)
        res = await D.discord_send_message(ctx, "tomfox", "about that", reply_to="older")
        m = f.dm("tomfox").msgs[-1]
        assert m.text == "[bot] about that" and m.reply_to == f.dm("tomfox").msgs[0].id
        assert '"[bot] about that"' in ctx.details[0] and 'Replying to: "older topic"' in ctx.details[0]
        assert "wasn't found" not in res.blocks[0]["text"]
    run(go)


def test_tool_sends_plainly_when_the_message_isnt_found():
    async def go(b, f, core):
        ctx = Ctx(b, core)
        res = await D.discord_send_message(ctx, "tomfox", "hello", reply_to="words nobody said")
        assert f.dm("tomfox").msgs[-1].reply_to == "" and texts(f) == ["[bot] hello"]
        assert "wasn't found" in res.blocks[0]["text"] and "Replying to" not in ctx.details[0]
    run(go)


def test_tool_without_reply_to_asks_first_as_before():
    async def go(b, f, core):
        ctx = Ctx(b, core)
        await D.discord_send_message(ctx, "tomfox", "hello")
        assert ctx.details == ['To: tomfox\n"[bot] hello"']
    run(go)
