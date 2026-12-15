"""Discord send tools -> background bridge only (real DiscordBridge service on the fake UI tree):
no main-client fallback anywhere, off / starting / restarting / not-logged-in / shown flows,
case-insensitive recipients, the composer race + one automatic re-open, startup log noise."""
import asyncio
import inspect
import logging
import random
from types import SimpleNamespace as NS

import pytest
from PIL import Image

from connor.modules.discord.bridge import client as C
from connor.modules.discord.bridge import service
from connor.hub import Hub
from connor.modules.discord.tools import send as D
from connor.modules.discord.tools import image as DI
from bridge_fakes import settings_ns, T0, FakeBackend, FakeDiscord, Msg


def make_fake():
    f = FakeDiscord()
    f.add_dm("carol.k", "carol.k", [Msg("carol.k", "hi", T0)])
    f.add_dm("LuLu ♥", "luluuser1", [Msg("LuLu ♥", "YEAH SO SEND IT", T0)])
    return f


def make_core(setting="off"):
    disc = NS(bridge=setting, friends=[NS(name="carol.k", aliases=[]), NS(name="LuLu", aliases=[])],
              bridge_poll_s=0.05, bridge_typing_cps=1000.0, bridge_park_after_s=120.0)
    return NS(hub=Hub(), settings=settings_ns(disc))


class Ctx:
    """ToolContext stand-in. `answers` maps confirm titles to True/False (default True)."""

    def __init__(self, bridge, core, answers=None):
        disc = core.settings.s.modules.section("discord")
        disc.send_enabled = True
        self.settings = NS(modules=NS(discord=disc))
        self._bridge, self.answers, self.confirms, self.cards = bridge, dict(answers or {}), [], []

    def service(self, name):
        return self._bridge if name == "discord_bridge" else None

    async def confirm(self, title, detail="", kind="generic", auto_approve_s=None, spoken=None, **_soft):
        self.confirms.append(title)
        return self.answers.get(title, True)

    async def card(self, kind, data):
        self.cards.append(kind)

    def file_url(self, p):
        return f"file:///{p}"

    async def run_sync(self, fn, *a, **kw):        # nothing may run desktop automation
        raise AssertionError("desktop automation used")


async def bridge_for(f, core):
    core.hub.bind_loop(asyncio.get_running_loop())
    b = service.DiscordBridge(core, make_backend=lambda: FakeBackend(f), launcher=lambda d, fl: None)
    b.media_dir = None
    return b


def sent_texts(f, dm):
    return [m.text for m in f.dm(dm).msgs if m.author == "Sammy"]


# ------------------------------------------------------------------ no fallback to the user's own client
def test_no_main_client_automation_left():
    for name in ("Driver", "run_flow", "send_image_desktop", "discord_open_dm", "_driver", "_open_recipient"):
        assert not hasattr(D, name), name
    for mod in (D, DI):
        src = inspect.getsource(mod)
        assert "import keyboard" not in src and "keyboard.send" not in src and "force_foreground" not in src
    from connor.tools import load_all, registry
    load_all()
    assert "discord_open_dm" not in registry.tools
    for t in ("discord_send_message", "discord_send_image"):
        assert "background Discord client" in registry.tools[t].description


# ------------------------------------------------------------------ setting off
def test_off_asks_to_start_then_sends_and_keeps_setting():
    async def go():
        f, core = make_fake(), make_core("off")
        b = await bridge_for(f, core)
        ctx = Ctx(b, core)
        try:
            assert b.readiness() == "off"
            res = await D.discord_send_message(ctx, "carol.k", "hello from the test")
            assert not res.is_error, res.summary()
            assert ctx.confirms == ["Send Discord message?", D.START_TITLE]
            assert sent_texts(f, "carol.k") == ["hello from the test"]
            assert b.status["mode"] == "hidden" and core.settings.s.modules.section("discord").bridge == "off"   # setting untouched
        finally:
            await b.stop_bridge()
    asyncio.run(go())


def test_off_declined_sends_nothing():
    async def go():
        f, core = make_fake(), make_core("off")
        b = await bridge_for(f, core)
        ctx = Ctx(b, core, answers={D.START_TITLE: False})
        res = await D.discord_send_message(ctx, "carol.k", "hello")
        assert res.is_error and "Background Discord is off - nothing was sent." in res.summary()
        assert b.status["mode"] == "stopped" and sent_texts(f, "carol.k") == []
    asyncio.run(go())


def test_image_tool_off_flow(tmp_path):
    async def go():
        f, core = make_fake(), make_core("off")
        b = await bridge_for(f, core)
        img = tmp_path / "p.png"
        Image.new("RGB", (16, 16), (200, 0, 0)).save(img)
        try:
            ctx = Ctx(b, core, answers={D.START_TITLE: False})
            res = await DI.discord_send_image(ctx, "carol.k", "path", path=str(img))
            assert res.is_error and "off" in res.summary() and f.sent_images == []
            res = await DI.discord_send_image(Ctx(b, core), "carol.k", "path", path=str(img))
            assert not res.is_error, res.summary()
            assert f.sent_images == [(["p.png"], "")]
        finally:
            await b.stop_bridge()
    asyncio.run(go())


# ------------------------------------------------------------------ setting on, client down / starting / restarting
def test_background_setting_but_stopped_starts_without_asking():
    async def go():
        f, core = make_fake(), make_core("background")
        b = await bridge_for(f, core)
        ctx = Ctx(b, core)
        try:
            res = await D.discord_send_message(ctx, "carol.k", "auto start")
            assert not res.is_error and D.START_TITLE not in ctx.confirms
            assert sent_texts(f, "carol.k") == ["auto start"]
        finally:
            await b.stop_bridge()
    asyncio.run(go())


def test_send_waits_while_starting():
    async def go():
        f, core = make_fake(), make_core("background")
        b = await bridge_for(f, core)
        try:
            starting = asyncio.create_task(b.start_bridge())
            await asyncio.sleep(0)
            assert b.readiness() == "starting"
            res = await D.discord_send_message(Ctx(b, core), "carol.k", "while starting")
            assert not res.is_error and sent_texts(f, "carol.k") == ["while starting"]
            await starting
        finally:
            await b.stop_bridge()
    asyncio.run(go())


def test_persona_send_during_restart_waits():
    # live 16:52: a persona draft was approved while hide() restarted the client ->
    # "bridge not running hidden (mode=stopped)" -> "bridge.send failed after 0"
    async def go():
        f, core = make_fake(), make_core("background")
        b = await bridge_for(f, core)
        await b.start_bridge()
        try:
            restart = asyncio.create_task(b.hide())
            await asyncio.sleep(0)
            b._last_send = 0.0
            assert await b.send("carol.k", "during restart") is True
            assert b.last_send_status == "confirmed"
            await restart
        finally:
            await b.stop_bridge()
    asyncio.run(go())


def test_persona_send_with_setting_off_fails_clearly():
    async def go():
        f, core = make_fake(), make_core("off")
        b = await bridge_for(f, core)
        assert await b.send("carol.k", "x") is False
        assert "Background Discord is off" in b.status["last_error"] and b.status["mode"] == "stopped"
    asyncio.run(go())


def test_not_logged_in_tells_user_to_log_in():
    async def go():
        f, core = make_fake(), make_core("background")
        f.logged_in = False
        b = await bridge_for(f, core)
        await b.start_bridge()
        ctx = Ctx(b, core)
        try:
            res = await D.discord_send_message(ctx, "carol.k", "hi")
            assert res.is_error and "log in via the Discord tab's Show button" in res.summary()
            assert D.START_TITLE not in ctx.confirms
        finally:
            await b.stop_bridge()
    asyncio.run(go())


def test_shown_on_desktop_is_read_only():
    async def go():
        f, core = make_fake(), make_core("background")
        b = await bridge_for(f, core)
        await b.show()
        try:
            res = await D.discord_send_message(Ctx(b, core), "carol.k", "hi")
            assert res.is_error and "Hide" in res.summary() and sent_texts(f, "carol.k") == []
        finally:
            await b.stop_bridge()
    asyncio.run(go())


def test_no_bridge_service():
    async def go():
        core = make_core("off")
        res = await D.discord_send_message(Ctx(None, core), "carol.k", "hi")
        assert res.is_error and "nothing was sent" in res.summary()
    asyncio.run(go())


# ------------------------------------------------------------------ recipient matching / composer race / retry
def test_case_and_symbol_insensitive_recipient():
    # live: send_image to 'LULU' (display "LuLu ♥", composer "Message @LuLu ♥")
    f = make_fake()
    ui = C.DiscordUI(FakeBackend(f), typing_cps=1000, rng=random.Random(1))
    for who in ("LULU", "lulu", "LuLu ♥", "luluuser1"):
        assert ui.ready_dm(who) == "LuLu ♥", who
    assert ui.send("LULU", "case test") is True
    assert sent_texts(f, "LuLu ♥") == ["case test"]
    assert C.norm("LuLu ♥") == C.norm("LULU") == "lulu"
    assert C.norm("ғᴀᴄᴇʟᴇss_ØNE.EXE") != ""                 # unicode names don't collapse to nothing


@pytest.mark.parametrize("kind", ["text", "image"])
def test_composer_renders_late_after_opening(kind, tmp_path):
    # live 11:15 / 13:09: right after leaving Friends the title switched but the composer
    # wasn't rendered yet -> "compose box not found / doesn't belong to the DM"
    f = make_fake()
    f.compose_delay = 8
    ui = C.DiscordUI(FakeBackend(f), typing_cps=1000, rng=random.Random(1))
    if kind == "text":
        assert ui.send("LuLu", "late composer") is True, ui.last_error
        assert sent_texts(f, "LuLu ♥") == ["late composer"]
    else:
        img = tmp_path / "p.png"
        Image.new("RGB", (16, 16)).save(img)
        assert ui.send_image("LULU", str(img)) is True, ui.last_error
        assert f.sent_images == [(["p.png"], "")]
    assert f.opens == 1


def test_composer_missing_reopens_once_then_sends():
    f = make_fake()
    f.compose_never_opens = 1                      # first open never renders a composer
    ui = C.DiscordUI(FakeBackend(f), typing_cps=1000, rng=random.Random(1))
    assert ui.send("carol.k", "after re-open") is True, ui.last_error
    assert f.opens == 2 and sent_texts(f, "carol.k") == ["after re-open"]


def test_composer_never_ready_fails_without_typing():
    f = make_fake()
    f.compose_never_opens = 5
    ui = C.DiscordUI(FakeBackend(f), typing_cps=1000, rng=random.Random(1))
    assert ui.send("carol.k", "never") is False
    assert "re-opened once" in ui.last_error and ui.last_send_status == "failed"
    assert f.opens == 2 and f.sent_enter() == 0 and not any(k[0] == "char" for k in f.keys)


# ------------------------------------------------------------------ unconfirmed reporting
def test_unconfirmed_is_reported_as_sent_dont_resend():
    async def go():
        f, core = make_fake(), make_core("background")
        f.hide_new = True                          # message goes out but never renders
        b = await bridge_for(f, core)
        await b.start_bridge()
        try:
            res = await D.discord_send_message(Ctx(b, core), "carol.k", "ghost")
            assert not res.is_error and "Don't resend" in res.summary()
            assert b.last_send_status == "unconfirmed" and b.status["sends_last_hour"] == 1
        finally:
            await b.stop_bridge()
    asyncio.run(go())


# ------------------------------------------------------------------ startup noise
def test_no_window_not_found_noise_while_starting(caplog):
    async def go():
        f, core = make_fake(), make_core("background")
        calls = {"n": 0}

        class SlowWindow(FakeBackend):
            def window(self):                       # window appears a little after launch
                calls["n"] += 1
                return None if calls["n"] < 4 else super().window()
        core.hub.bind_loop(asyncio.get_running_loop())
        b = service.DiscordBridge(core, make_backend=lambda: SlowWindow(f), launcher=lambda d, fl: None)
        with caplog.at_level(logging.INFO, logger="connor.modules.discord.bridge.service"):
            await b.start_bridge()
            await asyncio.sleep(0.2)
        try:
            assert b.status["mode"] == "hidden" and b.status["last_error"] == ""
            assert "window not found" not in caplog.text
        finally:
            await b.stop_bridge()
    asyncio.run(go())
