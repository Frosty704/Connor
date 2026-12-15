"""Incoming images/GIFs -> url (media viewer link) or path (crop) for the persona (fake UIA tree)."""
import asyncio
import random
import time

import pytest

from connor.modules.discord.bridge import client as C
from connor.modules.discord.bridge import service
from bridge_fakes import settings_ns, T0, FakeBackend, FakeDiscord, Msg

CDN = "https://cdn.discordapp.com/attachments/1/2/the-ruination.png"


def img(name="the-ruination.png", viewer_url=CDN):
    return [{"kind": "image", "url": "", "expose": False, "name": name, "viewer_url": viewer_url}]


def make(*msgs, media_dir=None):
    f = FakeDiscord()
    f.add_dm("tomfox", "tomfox", list(msgs))
    ui = C.DiscordUI(FakeBackend(f), typing_cps=1000, rng=random.Random(1))
    ui.media_dir = str(media_dir) if media_dir else None
    return f, ui


def test_viewer_link_gives_original_url_and_is_cached(tmp_path):
    f, ui = make(Msg("Sammy", "check this", T0), Msg("tomfox", "", T0 + 1, media=img()), media_dir=tmp_path)
    msgs = ui.read("tomfox")
    assert ui.resolve_media(msgs) == 1
    a = msgs[-1]["attachments"][0]
    assert a["url"] == CDN and "path" not in a
    assert f.viewer is None and f.viewer_opened == 1               # viewer closed again (Escape)
    again = ui.read("tomfox")
    assert ui.resolve_media(again) == 0 and again[-1]["attachments"][0]["url"] == CDN
    assert f.viewer_opened == 1                                    # cached: no second click
    assert "viewer (url=" in ui.last_media_debug or ui.last_media_debug == ""


def test_crop_fallback_when_viewer_has_no_link(tmp_path):
    from PIL import Image
    f, ui = make(Msg("tomfox", "", T0, media=img()), media_dir=tmp_path)
    f.viewer_link = False
    msgs = ui.read("tomfox")
    assert ui.resolve_media(msgs) == 1
    a = msgs[0]["attachments"][0]
    assert not a.get("url") and a["path"].endswith(f"{msgs[0]['id']}_0.png")
    with Image.open(a["path"]) as im:
        assert im.size == (120, 100)
    assert f.viewer is None and f.captures == 1
    # a fresh worker (core restart) reuses the crop on disk without capturing again
    ui2 = C.DiscordUI(FakeBackend(f), typing_cps=1000)
    ui2.media_dir = str(tmp_path)
    msgs2 = ui2.read("tomfox")
    assert ui2.resolve_media(msgs2) == 0 and msgs2[0]["attachments"][0]["path"] == a["path"]
    assert f.captures == 1


def test_blank_capture_rejected_and_failure_cached(tmp_path):
    f, ui = make(Msg("tomfox", "", T0, media=img()), media_dir=tmp_path)
    f.viewer_opens, f.capture_uniform = False, True
    msgs = ui.read("tomfox")
    assert ui.resolve_media(msgs) == 0
    a = msgs[0]["attachments"][0]
    assert not a.get("url") and not a.get("path")
    n = f.captures
    ui.resolve_media(ui.read("tomfox"))
    assert f.captures == n                                         # polls never retry a failure


def test_selection_since_my_last_message_newest_three(tmp_path):
    msgs_in = [Msg("tomfox", "", T0, media=img("old.png"))]           # before my reply: skipped
    msgs_in.append(Msg("Sammy", "ok", T0 + 1))
    msgs_in += [Msg("tomfox", "", T0 + 2 + i, media=img(f"n{i}.png", f"https://cdn.discordapp.com/attachments/1/{i}/n{i}.png"))
                for i in range(5)]
    f, ui = make(*msgs_in, media_dir=tmp_path)
    msgs = ui.read("tomfox")
    assert ui.resolve_media(msgs) == 3
    got = [(m["attachments"][0].get("url") if m["attachments"] else "mine") for m in msgs]
    assert not got[0] and got[1] == "mine"                         # older than my reply: untouched
    assert not any(got[2:4])                                       # only the newest 3 media messages
    assert [u.rsplit("/", 1)[-1] for u in got[4:]] == ["n2.png", "n3.png", "n4.png"]


def test_own_media_only_with_include_me_and_stickers_crop_only(tmp_path):
    f, ui = make(Msg("tomfox", "", T0, media=[{"kind": "sticker", "name": "Wumpus wave"}]),
                 Msg("Sammy", "", T0 + 1, media=img("sponge.png")), media_dir=tmp_path)
    msgs = ui.read("tomfox")
    assert ui.resolve_media(msgs) == 0                             # newest is mine -> nothing
    assert ui.resolve_media(msgs, include_me=True) == 2
    assert msgs[1]["attachments"][0]["url"] == CDN                 # own image via the viewer
    st = msgs[0]["attachments"][0]
    assert st["path"] and not st.get("url") and f.viewer_opened == 1   # sticker: crop, no viewer


def test_budget_bounds_work(tmp_path):
    f, ui = make(*[Msg("tomfox", "", T0 + i, media=img(f"a{i}.png")) for i in range(3)], media_dir=tmp_path)
    msgs = ui.read("tomfox")
    assert ui.resolve_media(msgs, budget_s=0.0) == 0 and f.viewer_opened == 0


# ------------------------------------------------------------------ service: payloads carry url/path
def make_core():
    from types import SimpleNamespace
    from connor.hub import Hub
    disc = SimpleNamespace(bridge="off", friends=[SimpleNamespace(name="tomfox")], bridge_poll_s=0.05,
                           bridge_typing_cps=1000.0, bridge_park_after_s=120.0)
    return SimpleNamespace(hub=Hub(), settings=settings_ns(disc))


def test_incoming_and_recent_messages_carry_media(tmp_path):
    async def go():
        f = FakeDiscord()
        f.add_dm("tomfox", "tomfox", [Msg("tomfox", "old", T0)])
        core = make_core()
        core.hub.bind_loop(asyncio.get_running_loop())
        b = service.DiscordBridge(core, make_backend=lambda: FakeBackend(f), launcher=lambda d, fl: None)
        b.media_dir = tmp_path / "incoming_media"
        b.media_debug_path = tmp_path / "media_debug.txt"
        await b.start_bridge()
        got = []

        async def cb(friend, msg):
            got.append(msg)
        b.on_incoming(cb)
        try:
            with f.lock:
                d = f.dm("tomfox")
                d.msgs.append(Msg("tomfox", "", T0 + 50, "9" * 19, media=img()))
                d.unread += 1
            end = time.monotonic() + 5
            while not got and time.monotonic() < end:
                await asyncio.sleep(0.02)
            assert got and got[0]["attachments"][0]["url"] == CDN
            assert "_node" not in got[0]["attachments"][0]
            msgs = await b.recent_messages("tomfox")
            assert msgs[-1]["attachments"][0]["url"] == CDN
            assert f.viewer_opened == 1                            # cached across poll + read
            f.viewer_link = False
            with f.lock:
                d.msgs.append(Msg("tomfox", "", T0 + 60, "9" * 18 + "8", media=img("two.png")))
            r = await b.core.hub.handlers["discord_bridge.read"]({"friend": "tomfox"}, None)
            assert r["messages"][-1]["attachments"][0]["path"].startswith(str(b.media_dir))
            assert b.media_debug_path.exists()
        finally:
            await b.stop_bridge()
    asyncio.run(go())


def test_media_viewer_detection():
    from connor.modules.discord.bridge.uia import Node
    link = Node("link", "Open in Browser", val=CDN)
    root = Node("window", children=[Node("group", cls="layer_x", children=[
        Node("group", cls="focusLock_x", children=[link])])]).link_parents()
    v = C.media_viewer(root)
    assert v is not None and C.viewer_url(v) == CDN
    assert C.media_viewer(Node("window", children=[Node("button", "Image")]).link_parents()) is None
