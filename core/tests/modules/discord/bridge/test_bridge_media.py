"""Attachments / GIF embeds in parsed messages, GIF URL sends, favorite GIFs (fake UIA tree)."""
import asyncio
import json
import random
import time

import pytest

from connor.modules.discord.bridge import client as C
from connor.modules.discord.bridge import service, winapi
from bridge_fakes import settings_ns, T0, FakeBackend, FakeDiscord, Msg

TENOR = "https://tenor.com/view/cat-dance-gif-123456789"
IMG = "https://cdn.discordapp.com/attachments/1/2/screenshot.png?ex=6743&is=6741&hm=abc"
ME = C.Account("Sammy", "sammy704")


def make(*msgs):
    f = FakeDiscord()
    f.add_dm("tomfox", "tomfox", list(msgs))
    f.add_dm("LuLu", "luluuser1")
    ui = C.DiscordUI(FakeBackend(f), typing_cps=1000, rng=random.Random(1))
    return f, ui


def parsed(f):
    f.open("tomfox")
    return C.parse_messages(f.build(), ME)


# ------------------------------------------------------------------ parsing
def test_plain_messages_have_empty_attachments():
    f, _ = make(Msg("tomfox", "hey", T0))
    (m,) = parsed(f)
    assert m["attachments"] == [] and m["text"] == "hey"


def test_tenor_gif_embed_with_hidden_url_text():
    # GIF from the picker: content is the Tenor URL, Discord hides it and shows the gifv embed
    f, _ = make(Msg("tomfox", TENOR, T0, media=[{"kind": "gif", "url": TENOR, "hides_text": True}]))
    (m,) = parsed(f)
    assert m["attachments"] == [{"url": TENOR, "kind": "gif", "name": "cat-dance-gif-123456789"}]
    assert m["text"] == TENOR                         # no longer "[attachment]"


def test_gif_embed_without_exposed_url_still_tagged_gif():
    f, _ = make(Msg("tomfox", TENOR, T0, media=[{"kind": "gif", "url": TENOR, "expose": False,
                                                   "hides_text": True}]))
    (m,) = parsed(f)
    assert [a["kind"] for a in m["attachments"]] == ["gif"]
    assert m["attachments"][0]["url"] is None
    assert m["text"] == "[gif]"


def test_gif_url_in_text_plus_embed_is_deduped():
    f, _ = make(Msg("tomfox", f"lol {TENOR}", T0, media=[{"kind": "gif", "url": TENOR}]))
    (m,) = parsed(f)
    assert m["text"] == f"lol {TENOR}"
    assert m["attachments"] == [{"url": TENOR, "kind": "gif", "name": "cat-dance-gif-123456789"}]


def test_image_attachment_with_and_without_href():
    f, _ = make(Msg("tomfox", "", T0, media=[{"kind": "image", "url": IMG}]),
                Msg("tomfox", "look", T0 + 1, media=[{"kind": "image", "url": IMG, "expose": False}]))
    a, b = parsed(f)
    assert a["attachments"] == [{"url": IMG, "kind": "image", "name": "screenshot.png"}]
    assert a["text"] == IMG
    assert b["attachments"] == [{"url": None, "kind": "image", "name": "image"}]
    assert b["text"] == "look"


def test_file_sticker_embed_and_reactions_ignored():
    f, _ = make(
        Msg("tomfox", "", T0, media=[{"kind": "file", "url": "https://cdn.discordapp.com/attachments/1/2/notes.zip",
                                        "name": "notes.zip"}]),
        Msg("tomfox", "", T0 + 1, media=[{"kind": "sticker", "name": "Wumpus wave"}], reactions=True),
        Msg("tomfox", "https://youtu.be/abc", T0 + 2,
            media=[{"kind": "embed", "url": "https://youtu.be/abc", "name": "Cool video"}]),
    )
    fil, stk, emb = parsed(f)
    assert fil["attachments"] == [{"url": "https://cdn.discordapp.com/attachments/1/2/notes.zip",
                                   "kind": "file", "name": "notes.zip"}]
    assert stk["attachments"] == [{"url": None, "kind": "sticker", "name": "Wumpus wave"}]
    assert stk["text"] == "[sticker: Wumpus wave]"
    assert emb["attachments"] == [{"url": "https://youtu.be/abc", "kind": "embed", "name": "Cool video"}]
    assert emb["text"] == "https://youtu.be/abc"


def test_plain_web_link_in_text_is_not_an_attachment():
    f, _ = make(Msg("tomfox", "see https://example.com/page ok", T0))
    (m,) = parsed(f)
    assert m["attachments"] == []


@pytest.mark.parametrize("url,kind", [
    ("https://media.tenor.com/abc/x.gif", "gif"), ("https://giphy.com/gifs/cat-3o7TKSjRrfIPjeiVyM", "gif"),
    ("https://cdn.discordapp.com/attachments/1/2/a.mp4", "video"), ("https://x.y/a.JPG", "image"),
    ("https://cdn.discordapp.com/attachments/1/2/a.pdf", "file"), ("https://example.com/", "embed"),
])
def test_media_kind(url, kind):
    assert C.media_kind(url) == kind


@pytest.mark.parametrize("url,title", [
    ("https://tenor.com/view/cat-dance-gif-123", "cat dance"),
    ("https://tenor.com/en-GB/view/happy-friday-dance-gif-25814720", "happy friday dance"),
    ("https://giphy.com/gifs/funny-cat-3o7TKSjRrfIPjeiVyM", "funny cat"),
    ("https://media.tenor.com/AbCdEfGhIjK/spongebob-wait.gif", "spongebob wait"),
    ("https://media.giphy.com/media/3o7TKSjRrfIPjeiVyM/giphy.gif", "gif"),
])
def test_gif_title(url, title):
    assert C.gif_title(url) == title


# ------------------------------------------------------------------ sending a GIF
def test_send_long_gif_url_verified_via_embed():
    f, ui = make(Msg("tomfox", "send a gif", T0))
    url = "https://tenor.com/view/" + "-".join(["very-long-slug"] * 15) + "-gif-25814720"
    assert len(url) > 200
    assert ui.send("tomfox", f"  {url}\n") is True
    sent = f.dm("tomfox").msgs[-1]
    assert sent.text == url and f.sent_enter() == 1
    assert "\n" not in "".join(k[1] for k in f.keys if k[0] == "char")


def test_send_gif_url_verified_when_embed_url_hidden():
    f, ui = make(Msg("tomfox", "send a gif", T0))
    f.embed_url_exposed = False
    assert ui.send("tomfox", TENOR) is True


# ------------------------------------------------------------------ favorites (client)
FAVS = [(f"fav-number-{i}-gif-{1000 + i}", f"https://klipy.com/gifs/fav-number-{i}") for i in range(14)]
LIVE_SLUGS = ["hop-on-vrchat-vrchat", "GIF 5", "k_jax-dubstep", "GvsXaYhWQAAsFvx", "ezgif-7-7f6c6d17b9"]


@pytest.mark.parametrize("gif_button,percent", [(False, True), (True, True), (False, False)])
def test_favorite_gifs_reads_all_scrolls_and_closes(gif_button, percent):
    # gif_button False = live layout (narrow window): "Add Emoji" -> expression picker -> GIFs tab
    # percent False = scroller without ScrollPattern percentages (LargeIncrement fallback)
    f, ui = make(Msg("tomfox", "hey", T0))
    f.gif_button_shown, f.scroll_percent = gif_button, percent
    f.favorites = FAVS
    gifs = ui.favorite_gifs()
    assert [g["slug"] for g in gifs] == [s for s, _ in FAVS]   # all 14 (virtualized, 6 per screen)
    assert gifs[0] == {"slug": "fav-number-0-gif-1000", "title": "fav number 0", "url": None, "pct": 0.0}
    assert ui.fav_resume is None
    if percent:
        assert gifs[-1]["pct"] == 100.0 and f.scroll_calls >= 3
    assert f.expr_tab is None                                   # picker closed again (Escape)
    assert ("key", winapi.VK_ESCAPE) in f.keys
    assert f.channel is None                                    # opened a read DM, went back to Friends
    assert f.sent_enter() == 0 and not any(k[0] == "char" for k in f.keys) and f.picked == []


@pytest.mark.parametrize("stages", [1, 3, 6])
def test_favorites_waits_for_staged_render(stages):
    # live failure: "GIF picker has no 'Favorites' category" - tiles render ~0.5 s after the panel
    f, ui = make(Msg("tomfox", "hey", T0))
    f.favorites, f.render_stages = FAVS[:5], stages
    assert len(ui.favorite_gifs()) == 5, ui.last_error


@pytest.mark.parametrize("view,offset", [("favorites", 6), ("trending", 0)])
def test_favorites_from_restored_picker_state(view, offset):
    # picker reopens in its last view: Favorites scrolled down, or Trending (needs Back)
    f, ui = make(Msg("tomfox", "hey", T0))
    f.favorites, f.reopen_view, f.fav_offset = FAVS, view, offset
    gifs = ui.favorite_gifs()
    assert [g["slug"] for g in gifs] == [s for s, _ in FAVS]        # starts at the top anyway
    assert f.expr_tab is None and f.channel is None
    assert C.gif_view_state(None) == "closed"


def test_gif_view_states():
    f, ui = make(Msg("tomfox", "hey", T0))
    f.favorites = FAVS[:3]
    f.open("tomfox")
    f.active = True
    f._open_tab("gif")
    assert C.gif_view_state(C.gif_picker(f.build())) == "categories"
    f.gif_view = "trending"
    assert C.gif_view_state(C.gif_picker(f.build())) == "other"
    f.gif_view = "favorites"
    assert C.gif_view_state(C.gif_picker(f.build())) == "favorites"
    f.render_stages = 1
    f._open_tab("gif")
    assert C.gif_view_state(C.gif_picker(f.build())) == "loading"


def test_favorite_gifs_in_chunks_resumes():
    f, ui = make(Msg("tomfox", "hey", T0))
    f.favorites = [(f"g-{i}", "") for i in range(60)]
    seen, start, chunks = [], 0.0, 0
    while True:
        part = ui.favorite_gifs(start_pct=start, budget_s=0.5)       # fake clock: ~2 steps per chunk
        seen += [g["slug"] for g in part]
        chunks += 1
        assert f.expr_tab is None and f.channel is None              # each chunk closes + goes home
        if ui.fav_resume is None:
            break
        assert ui.fav_resume > start
        start = ui.fav_resume
    assert chunks > 2 and set(seen) == {s for s, _ in f.favorites}


def test_slow_set_scroll_switches_to_posted_wheel():
    f, ui = make(Msg("tomfox", "hey", T0))
    f.favorites = [(f"g-{i}", "") for i in range(40)]
    orig_set = f._set_scroll
    slow = {"n": 0}

    def slow_set(pct):                     # live: ~2 s per SetScrollPercent on the GIF grid
        slow["n"] += 1
        f.clock += 2.0
        return orig_set(pct)
    f._set_scroll = slow_set
    wheels = []

    def wheel(h, x, y, delta):
        wheels.append(delta)
        cur, view = f._scroll_info()
        orig_set(cur + (-delta / 120 * 100) / 600 * view)        # grid is 600 px tall in the fake
    ui.b.wheel = wheel
    orig_build = f._build

    def with_rect():
        root = orig_build()
        for n in root.walk():
            if n.has_cls("scrollerBase"):
                n._rect = (0, 100, 500, 700)
        return root
    f._build = with_rect
    gifs = ui.favorite_gifs()
    assert {g["slug"] for g in gifs} == {s for s, _ in f.favorites}
    assert slow["n"] == 1 and len(wheels) >= 3 and all(d < 0 for d in wheels)


def test_favorite_titles_from_live_slugs():
    f, ui = make()
    f.favorites = [(s, "") for s in LIVE_SLUGS]
    assert [g["title"] for g in ui.favorite_gifs()] == [
        "hop on vrchat vrchat", "gif 5", "k jax dubstep", "GvsXaYhWQAAsFvx", "ezgif 7"]


def test_favorite_urls_used_when_exposed():
    f, ui = make()
    f.favorites, f.expose_fav_urls = FAVS[:2], True
    assert [g["url"] for g in ui.favorite_gifs()] == [u for _, u in FAVS[:2]]


@pytest.mark.parametrize("label", ["GIF", "Select GIF", "Open GIF picker"])
def test_gif_button_labels(label):
    from connor.modules.discord.bridge.uia import Node
    row = Node("group", cls="buttons__74017", children=[Node("button", "Send a gift"), Node("button", label)])
    root = Node("group", children=[Node("group", cls="channelTextArea_x", children=[row])]).link_parents()
    assert C.gif_button(root).name == label
    assert C.gif_button(Node("group", children=[Node("button", "Gift")]).link_parents()) is None


def test_favorite_gifs_skips_unread_dms_and_keeps_open_dm():
    f, ui = make(Msg("tomfox", "hey", T0))
    f.favorites = FAVS[:3]
    f.dm("tomfox").unread = 2
    assert len(ui.favorite_gifs()) == 3
    assert f.dm("tomfox").unread == 2                         # never opened the unread DM
    f.open("tomfox")
    assert len(ui.favorite_gifs()) == 3 and f.channel == "tomfox"


def test_favorite_gifs_empty_sets_error():
    f, ui = make()
    assert ui.favorite_gifs() == []
    assert "no entries" in ui.last_error and f.expr_tab is None
    assert "gif-picker-tab-panel" in ui.last_debug              # dump for diagnosis


# ------------------------------------------------------------------ send_favorite_gif (client)
def test_send_favorite_gif_exact_after_scrolling():
    f, ui = make(Msg("tomfox", "send a gif", T0))
    f.favorites = FAVS
    assert ui.send_favorite_gif("tomfox", "fav-number-12-gif-1012") is True
    assert f.picked == ["fav-number-12-gif-1012"]
    m = f.dm("tomfox").msgs[-1]
    assert m.author == "Sammy" and m.media[0]["kind"] == "gif"
    assert f.expr_tab is None and f.sent_enter() == 0 and not any(k[0] == "char" for k in f.keys)


def test_send_favorite_gif_jumps_to_hint():
    f, ui = make(Msg("tomfox", "send a gif", T0))
    f.favorites = [(f"g-{i}", "") for i in range(200)]
    pct = next(g["pct"] for g in ui.favorite_gifs() if g["slug"] == "g-170")
    f.scroll_calls = 0
    assert ui.send_favorite_gif("tomfox", "g-170", hint_pct=pct) is True
    assert f.picked == ["g-170"] and f.scroll_calls <= 6            # jumped, didn't walk 170 items


def test_send_favorite_gif_fuzzy_and_no_match():
    f, ui = make(Msg("tomfox", "send a gif", T0))
    f.favorites = [(s, "") for s in LIVE_SLUGS] + FAVS[:8]
    assert ui.send_favorite_gif("tomfox", "hop-on-vrchat-vrcht") is True    # fuzzy >= 0.8
    assert ui.send_favorite_gif("tomfox", "k jax dubstep") is True          # title also matches
    assert f.picked == ["hop-on-vrchat-vrchat", "k_jax-dubstep"]
    assert ui.send_favorite_gif("tomfox", "dancing banana") is False
    assert "no favorite GIF matching" in ui.last_error and len(f.picked) == 2
    assert f.expr_tab is None


def test_send_favorite_gif_refuses_unknown_friend_and_channels():
    f, ui = make()
    f.favorites = FAVS[:3]
    assert ui.send_favorite_gif("nobody", FAVS[0][0]) is False
    assert ui.send_favorite_gif("#general", FAVS[0][0]) is False
    assert f.picked == [] and f.expr_tab is None


def test_send_favorite_gif_unverified_returns_false():
    f, ui = make(Msg("tomfox", "hi", T0))
    f.favorites = FAVS[:3]
    f._pick_gif = lambda slug, url: None                         # click does nothing
    assert ui.send_favorite_gif("tomfox", FAVS[1][0]) is False
    assert "nothing was sent" in ui.last_error and ui.last_send_status == "failed"


def test_favorite_gifs_no_picker_button():
    f, ui = make()
    orig = f._build

    def no_btn():
        root = orig()
        for n in root.walk():
            n.children = [c for c in n.children if c.name not in ("Open GIF picker", "Add Emoji")]
        return root
    f._build = no_btn
    assert ui.favorite_gifs() == []
    assert "no GIF / emoji picker button" in ui.last_error and "Send a gift" in ui.last_error
    assert f.channel is None


def test_favorite_gifs_without_gifs_tab_closes_picker():
    f, ui = make()
    orig = f._build

    def no_tab():
        root = orig()
        for n in root.walk():
            n.children = [c for c in n.children if c.aid != "gif-picker-tab"]
        return root
    f._build = no_tab
    assert ui.favorite_gifs() == [] and "no GIFs tab" in ui.last_error
    assert f.expr_tab is None


# ------------------------------------------------------------------ favorites (service, cache)
def make_core(**kw):
    from types import SimpleNamespace
    from connor.hub import Hub
    disc = SimpleNamespace(bridge="off", friends=[SimpleNamespace(name="tomfox")], bridge_poll_s=0.05,
                           bridge_typing_cps=1000.0, bridge_park_after_s=120.0)
    for k, v in kw.items():
        setattr(disc, k, v)
    return SimpleNamespace(hub=Hub(), settings=settings_ns(disc))


async def started(core, f, tmp_path):
    core.hub.bind_loop(asyncio.get_running_loop())
    b = service.DiscordBridge(core, make_backend=lambda: FakeBackend(f), launcher=lambda d, fl: None)
    b.gif_cache_path = tmp_path / "discord_favorite_gifs.json"
    b.gif_debug_path = tmp_path / "gif_debug.txt"
    b.gif_partial_path = tmp_path / "discord_favorite_gifs.partial.json"
    b.shot_path = tmp_path / "shots" / "bridge.png"
    await b.start_bridge()
    return b


def test_service_favorite_gifs_cache_and_refresh(tmp_path):
    async def go():
        f, _ = make(Msg("tomfox", "hey", T0))
        f.favorites = FAVS[:3]
        b = await started(make_core(), f, tmp_path)
        try:
            assert await b.favorite_gifs() == []                     # no cache: background refresh
            await b._fav_task
            gifs = await b.favorite_gifs()
            assert len(gifs) == 3
            d = json.loads(b.gif_cache_path.read_text(encoding="utf-8"))
            assert len(d["gifs"]) == 3 and abs(d["ts"] - time.time()) < 60
            f.favorites = FAVS[:5]
            assert len(await b.favorite_gifs()) == 3                 # cached
            assert b._fav_task.done() and not b._maybe_refresh_favorites()   # re-read at most daily
            assert len(await b.favorite_gifs(refresh=True)) == 5
            d["ts"] = time.time() - 2 * 86400                        # older than a day...
            d["gifs"] = d["gifs"][:1]
            b.gif_cache_path.write_text(json.dumps(d), encoding="utf-8")
            b._fav_last_attempt = 0.0
            b._note_dm_activity()                                    # ...but a DM conversation is active
            assert len(await b.favorite_gifs()) == 1 and b._fav_task.done()
            b._last_dm_activity -= service.FAV_IDLE_S + 1           # 10 min quiet
            assert len(await b.favorite_gifs()) == 1                 # stale returned now, re-read behind
            await b._fav_task
            assert len(await b.favorite_gifs()) == 5
            res = await b.core.hub.handlers["discord_bridge.favorite_gifs"]({"refresh": True}, None)
            st = b.status["favorite_gifs"]
            assert len(res) == 5 and st["refreshing"] is False and st["read"] == 5 and "seconds" in st
        finally:
            await b.stop_bridge()
    asyncio.run(go())


def test_service_favorite_gifs_failure_sets_last_error(tmp_path):
    async def go():
        f, _ = make()
        b = await started(make_core(), f, tmp_path)
        try:
            assert await b.favorite_gifs(refresh=True) == []
            assert b.status["last_error"].startswith("favorite_gifs:") and "no entries" in b.status["last_error"]
            assert not b.gif_cache_path.exists()
            assert "gif-picker-tab-panel" in b.gif_debug_path.read_text(encoding="utf-8")
        finally:
            await b.stop_bridge()
    asyncio.run(go())


def test_service_favorites_without_urls_are_cached(tmp_path):
    async def go():
        f, _ = make(Msg("tomfox", "hey", T0))
        f.favorites = [(s, "") for s in LIVE_SLUGS]
        b = await started(make_core(), f, tmp_path)
        try:
            gifs = await b.favorite_gifs(refresh=True)
            assert gifs[0] == {"slug": "hop-on-vrchat-vrchat", "title": "hop on vrchat vrchat", "url": None,
                               "pct": 0.0}
            assert b._read_gif_cache()[0] == gifs
            assert not b.status["last_error"].startswith("favorite_gifs")
        finally:
            await b.stop_bridge()
    asyncio.run(go())


def test_service_chunked_refresh_and_send_uses_cached_position(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "FAV_CHUNK_S", 0.5)                 # fake clock: a few steps per chunk
    async def go():
        f, _ = make(Msg("tomfox", "hey", T0))
        f.favorites = [(f"cat-{i}-dance", "") for i in range(80)]
        b = await started(make_core(), f, tmp_path)
        try:
            gifs = await b.favorite_gifs(refresh=True)
            assert [g["slug"] for g in gifs] == [s for s, _ in f.favorites]
            assert f.expr_tab is None and f.channel is None
            assert b._resolve_favorite(gifs, "cat 77 dance")[0] == "cat-77-dance"   # title -> slug
            assert b._resolve_favorite(gifs, "cat-77-dnce")[0] == "cat-77-dance"    # fuzzy
            f.scroll_calls, b._last_send = 0, 0.0
            assert await b.send_favorite_gif("tomfox", "cat 77 dance") is True
            assert f.picked == ["cat-77-dance"] and f.scroll_calls <= 6
        finally:
            await b.stop_bridge()
    asyncio.run(go())


def test_service_read_resumes_after_failure_and_restart(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "FAV_CHUNK_S", 0.5)
    shots = []
    monkeypatch.setattr(service.DiscordBridge, "_capture",
                        lambda self, out: (shots.append(str(out)) or True, "@tomfox - Discord"))

    async def go():
        f, _ = make(Msg("tomfox", "hey", T0))
        f.favorites = [(f"cat-{i}-dance", "") for i in range(80)]
        b = await started(make_core(), f, tmp_path)
        orig = f._build
        calls = {"n": 0}

        def breaks_later():                      # picker stops rendering tiles after a while
            calls["n"] += 1
            root = orig()
            if calls["n"] > 60:
                for n in root.walk():
                    n.children = [c for c in n.children if c.name != "Favorites"]
            return root
        f._build = breaks_later
        try:
            part = await b.favorite_gifs(refresh=True)
            assert 0 < len(part) < 80                                  # stopped part-way...
            assert not b.gif_cache_path.exists() and b.gif_partial_path.exists()
            assert "partial" in b.status["last_error"]
            assert shots and shots[-1].endswith("gif_debug.png")       # screenshot next to the dump
            assert await b.favorite_gifs() == part                    # partial served meanwhile
        finally:
            await b.stop_bridge()
        # "restart": a new bridge resumes from the saved scroll position
        f._build = orig
        f.scroll_calls = 0
        b2 = await started(make_core(), f, tmp_path)
        try:
            first_start = []
            real = f._set_scroll
            f._set_scroll = lambda pct: (first_start.append(pct) if not first_start else None) or real(pct)
            full = await b2.favorite_gifs(refresh=True)
            assert [g["slug"] for g in full] == [s for s, _ in f.favorites]
            assert first_start and first_start[0] > 0                 # didn't start over at the top
            assert b2.gif_cache_path.exists() and not b2.gif_partial_path.exists()
        finally:
            await b2.stop_bridge()
    asyncio.run(go())


def test_screenshot_api_and_hub(tmp_path, monkeypatch):
    async def go():
        f, _ = make()
        b = await started(make_core(), f, tmp_path)
        b.shot_path = tmp_path / "shots" / "bridge.png"

        def cap(out):
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(b"png")
            return True, "Friends - Discord"
        b._capture = cap
        try:
            assert await b.screenshot() == b.shot_path and b.shot_path.exists()
            r = await b.core.hub.handlers["discord_bridge.screenshot"]({}, None)
            assert r == {"path": str(b.shot_path), "url": None, "title": "Friends - Discord"}
            b.core.file_url = lambda p: f"http://x/files/{p.name}"
            assert (await b.core.hub.handlers["discord_bridge.screenshot"]({}, None))["url"] == \
                "http://x/files/bridge.png"
            b._capture = lambda out: (False, "")
            assert await b.screenshot() is None
            assert "error" in await b.core.hub.handlers["discord_bridge.screenshot"]({}, None)
        finally:
            await b.stop_bridge()
    asyncio.run(go())


def test_service_send_favorite_gif_paced_counted_and_hub(tmp_path):
    async def go():
        f, _ = make(Msg("tomfox", "hey", T0))
        f.favorites = FAVS[:4]
        b = await started(make_core(bridge_max_sends_per_hour=2), f, tmp_path)
        try:
            b._last_send = 0.0
            assert await b.send_favorite_gif("tomfox", FAVS[2][0]) is True
            assert b.status["sends_last_hour"] == 1 and f.picked == [FAVS[2][0]]
            b._last_send = 0.0
            h = b.core.hub.handlers["discord_bridge.send_favorite_gif"]
            assert await h({"friend": "tomfox", "slug": FAVS[3][0]}, None) == {"ok": True, "status": "confirmed",
                                                                                 "error": ""}
            b._last_send = 0.0
            r = await h({"friend": "tomfox", "slug": FAVS[0][0]}, None)        # cap 2/h reached
            assert r["ok"] is False and "hourly send limit" in r["error"] and len(f.picked) == 2
            assert (await h({"friend": "tomfox"}, None))["ok"] is False
        finally:
            await b.stop_bridge()
    asyncio.run(go())


def test_incoming_payload_has_attachments(tmp_path):
    async def go():
        f, _ = make(Msg("tomfox", "old", T0))
        b = await started(make_core(), f, tmp_path)
        got = []

        async def cb(friend, msg):
            got.append(msg)
        b.on_incoming(cb)
        try:
            with f.lock:
                d = f.dm("tomfox")
                d.msgs.append(Msg("tomfox", TENOR, T0 + 50, "9" * 19, media=[{"kind": "gif", "url": TENOR,
                                                                                   "hides_text": True}]))
                d.unread += 1
            end = time.monotonic() + 3
            while not got and time.monotonic() < end:
                await asyncio.sleep(0.02)
            assert got and got[0]["text"] == TENOR
            assert got[0]["attachments"] == [{"url": TENOR, "kind": "gif", "name": "cat-dance-gif-123456789"}]
        finally:
            await b.stop_bridge()
    asyncio.run(go())
