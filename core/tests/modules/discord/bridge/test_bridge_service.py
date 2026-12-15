import asyncio
import threading
import time
from types import SimpleNamespace

import pytest

from connor.modules.discord.bridge import service, winapi
from connor.hub import Hub
from bridge_fakes import settings_ns, T0, FakeBackend, FakeDiscord, Msg


def make_core(friends=("tomfox",), **kw):
    disc = SimpleNamespace(bridge="off", friends=[SimpleNamespace(name=n) for n in friends],
                           bridge_poll_s=0.05, bridge_typing_cps=1000.0, bridge_park_after_s=120.0)
    for k, v in kw.items():
        setattr(disc, k, v)
    return SimpleNamespace(hub=Hub(), settings=settings_ns(disc))


def make_fake():
    f = FakeDiscord()
    f.add_dm("tomfox", "tomfox", [Msg("tomfox", "old", T0), Msg("Sammy", "older reply", T0 + 1)])
    f.add_dm("LuLu", "luluuser1", [Msg("LuLu", "hi", T0)])
    return f


async def started(core, f):
    core.hub.bind_loop(asyncio.get_running_loop())
    launches = []
    b = service.DiscordBridge(core, make_backend=lambda: FakeBackend(f),
                              launcher=lambda desk, flags: launches.append((desk, flags)))
    st = await b.start_bridge()
    return b, st, launches


async def until(pred, timeout=3.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        await asyncio.sleep(0.02)
    return False


def test_start_status_and_flags():
    async def go():
        core = make_core()
        f = make_fake()
        b, st, launches = await started(core, f)
        try:
            assert st["mode"] == "hidden" and st["running"] and st["logged_in"]
            assert st["desktop"] == winapi.DESKTOP_NAME
            assert st["account"] == {"display": "Sammy", "username": "sammy704"}
            assert launches == [(winapi.DESKTOP_NAME, ["--force-renderer-accessibility"])]
            for k in ("mode", "running", "logged_in", "desktop", "last_error"):
                assert k in b.status
        finally:
            await b.stop_bridge()
        assert b.status["mode"] == "stopped"
    asyncio.run(go())


def workers():
    return [t for t in threading.enumerate() if t.name == "discord-bridge" and t.is_alive()]


def test_show_and_hide_leave_one_worker():
    async def go():
        core = make_core()
        b, _, _ = await started(core, make_fake())
        try:
            await b.show()
            await b.hide()
            assert b.status["mode"] == "hidden"
            assert await until(lambda: len(workers()) == 1), len(workers())
        finally:
            await b.stop_bridge()
    asyncio.run(go())


def test_starting_again_after_an_error_replaces_the_worker():
    """A second poller on the wrong desktop kept reporting a missing window on a healthy bridge."""
    async def go():
        core = make_core()
        b, _, _ = await started(core, make_fake())
        first = b._worker
        try:
            b._mode = "error"
            await b.start_bridge()
            assert b._worker is not first and b.status["mode"] == "hidden"
            assert await until(lambda: not first.is_alive())
            assert len(workers()) == 1
        finally:
            await b.stop_bridge()
    asyncio.run(go())


def test_a_replaced_worker_stops_by_itself():
    async def go():
        core = make_core()
        b, _, _ = await started(core, make_fake())
        first = b._worker
        try:
            b._worker = None                    # lost track of it, however that happened
            assert await until(lambda: not first.is_alive())
        finally:
            await b.stop_bridge()
    asyncio.run(go())


def test_hiding_twice_restarts_discord_once():
    async def go():
        core = make_core()
        b, _, launches = await started(core, make_fake())
        try:
            await b.show()
            await b.hide()
            n = len(launches)
            await b.hide()
            assert len(launches) == n
        finally:
            await b.stop_bridge()
    asyncio.run(go())


def test_incoming_from_watched_friend_unread():
    async def go():
        core = make_core()
        f = make_fake()
        b, _, _ = await started(core, f)
        got = []

        async def cb(friend, msg):
            got.append((friend, msg))
        b.on_incoming(cb)
        try:
            f.incoming("tomfox", "yo are you free")
            f.incoming("tomfox", "wanna play")
            assert await until(lambda: len(got) >= 2)
            await asyncio.sleep(0.2)
            assert [g[1]["text"] for g in got] == ["yo are you free", "wanna play"]      # no history, no dupes
            friend, m = got[0]
            assert friend == "tomfox" and m["author"] == "them" and m["name"] == "tomfox"
            assert set(m) == {"author", "name", "text", "ts", "id", "attachments"}
            assert m["attachments"] == []
            # follow-up while the DM is open (no unread badge) is still picked up
            f.incoming("tomfox", "hello??")
            assert await until(lambda: len(got) == 3)
            assert got[2][1]["text"] == "hello??"
        finally:
            await b.stop_bridge()
    asyncio.run(go())


def test_unwatched_friend_left_unread():
    async def go():
        core = make_core(friends=("tomfox",))
        f = make_fake()
        b, _, _ = await started(core, f)
        got = []
        b.on_incoming(lambda fr, m: got.append(fr) or asyncio.sleep(0))
        try:
            f.incoming("LuLu", "secret")
            await asyncio.sleep(0.4)
            assert got == []
            assert f.dm("LuLu").unread == 1 and f.channel != "LuLu"
            assert {"name": "LuLu", "count": 1} in b.status["unread"]
        finally:
            await b.stop_bridge()
    asyncio.run(go())


def test_watch_all():
    async def go():
        core = make_core(friends=(), bridge_watch_all=True)
        f = make_fake()
        b, _, _ = await started(core, f)
        got = []

        async def cb(fr, m):
            got.append((fr, m["text"]))
        b.on_incoming(cb)
        try:
            f.incoming("LuLu", "ping")
            assert await until(lambda: got == [("LuLu", "ping")])
        finally:
            await b.stop_bridge()
    asyncio.run(go())


def test_parks_on_friends_when_idle():
    async def go():
        core = make_core(bridge_park_after_s=0.1)
        f = make_fake()
        b, _, _ = await started(core, f)
        try:
            f.incoming("tomfox", "hey")
            assert await until(lambda: f.channel == "tomfox")
            assert await until(lambda: f.channel is None, 3.0)
        finally:
            await b.stop_bridge()
    asyncio.run(go())


def test_recent_messages_and_send():
    async def go():
        core = make_core()
        f = make_fake()
        b, _, _ = await started(core, f)
        try:
            msgs = await b.recent_messages("tomfox", limit=30)
            assert [(m["author"], m["text"]) for m in msgs] == [("them", "old"), ("me", "older reply")]
            b._last_send = 0.0
            assert await b.send("tomfox", "sounds good") is True
            assert f.dm("tomfox").msgs[-1].text == "sounds good"
            assert b.status["sends_last_hour"] == 1
            assert await b.send("nobody", "x") is False
            assert "nobody" in b.status["last_error"]
        finally:
            await b.stop_bridge()
    asyncio.run(go())


def test_send_rate_cap():
    async def go():
        core = make_core(bridge_max_sends_per_hour=1)
        f = make_fake()
        b, _, _ = await started(core, f)
        try:
            b._sends.append(time.time())
            assert await b.send("tomfox", "x") is False
            assert f.sent_enter() == 0
            assert "bridge hourly send limit reached" in b.status["last_error"]
        finally:
            await b.stop_bridge()
    asyncio.run(go())


@pytest.mark.parametrize("cap", [0, None, "missing"])
def test_send_cap_zero_or_unset_is_unlimited(cap):
    async def go():
        core = make_core() if cap == "missing" else make_core(bridge_max_sends_per_hour=cap)
        f = make_fake()
        b, _, _ = await started(core, f)
        try:
            for _ in range(40):
                b._sends.append(time.time())
            b._last_send = 0.0
            assert await b.send("tomfox", "still sending") is True
            assert f.sent_enter() == 1
        finally:
            await b.stop_bridge()
    asyncio.run(go())


def test_settings_default_cap_is_unlimited_and_old_default_migrates(tmp_path):
    import json
    from connor.config import Settings, SettingsStore
    assert Settings().modules.section("discord").bridge_max_sends_per_hour == 0
    p = tmp_path / "settings.json"
    # pre-modules settings files (top-level "discord"), moved by the settings migration
    p.write_text(json.dumps({"discord": {"bridge_max_sends_per_hour": 30}}), encoding="utf-8")
    assert SettingsStore(p).s.modules.section("discord").bridge_max_sends_per_hour == 0          # old auto-saved default
    p.write_text(json.dumps({"discord": {"bridge_max_sends_per_hour": 30, "bridge_send_cap_v": 1}}),
                 encoding="utf-8")
    assert SettingsStore(p).s.modules.section("discord").bridge_max_sends_per_hour == 30         # explicit choice kept
    p.write_text(json.dumps({"discord": {"bridge_max_sends_per_hour": 12}}), encoding="utf-8")
    assert SettingsStore(p).s.modules.section("discord").bridge_max_sends_per_hour == 12


def test_api_refuses_when_not_running():
    async def go():
        core = make_core()
        core.hub.bind_loop(asyncio.get_running_loop())
        b = service.DiscordBridge(core, make_backend=lambda: FakeBackend(make_fake()), launcher=lambda d, fl: None)
        assert await b.recent_messages("tomfox") == []
        assert await b.send("tomfox", "hi") is False
        assert b.status["mode"] == "stopped"
    asyncio.run(go())


def test_logged_out_reports_false():
    async def go():
        core = make_core()
        f = make_fake()
        f.logged_in = False
        b, st, _ = await started(core, f)
        try:
            assert st["logged_in"] is False
            assert await b.send("tomfox", "x") is False
        finally:
            await b.stop_bridge()
    asyncio.run(go())


def test_hub_commands_registered():
    core = make_core()
    service.DiscordBridge(core, make_backend=lambda: None, launcher=lambda d, fl: None)
    for c in ("status", "start", "stop", "show", "hide", "favorite_gifs", "send_favorite_gif"):
        assert f"discord_bridge.{c}" in core.hub.handlers


def test_autostart_only_in_background_mode():
    async def go():
        core = make_core(bridge="off")
        core.hub.bind_loop(asyncio.get_running_loop())
        b = service.DiscordBridge(core, make_backend=lambda: FakeBackend(make_fake()), launcher=lambda d, fl: None)
        await b.start()
        await asyncio.sleep(0.05)
        assert b.status["mode"] == "stopped"
    asyncio.run(go())


def test_create():
    core = make_core()
    assert service.create(core).name == "discord_bridge"


# ------------------------------------------------------------------ winapi (pure parts)
@pytest.mark.parametrize("path,ok", [
    (r"C:\Users\u\AppData\Local\Discord\app-1.0.9266\Discord.exe", True),
    (r"C:\Users\u\AppData\Local\DiscordCanary\app-1.0.1290\DiscordCanary.exe", False),
    (r"C:\Users\u\AppData\Local\DiscordCanary\app-1.0.1290\Discord.exe", False),
    (r"C:\Users\u\AppData\Local\DiscordPTB\app-1.0.1\DiscordPTB.exe", False),
    (r"C:\Users\u\AppData\Local\Discord\Update.exe", False),
    ("", False),
])
def test_stable_exe(path, ok):
    assert winapi.is_build_exe(path, "stable") is ok


def test_latest_app_exe(tmp_path):
    for v in ("app-1.0.9042", "app-1.0.9266", "app-1.0.10000", "app-1.0.99999"):
        (tmp_path / v).mkdir()
    for v in ("app-1.0.9042", "app-1.0.9266", "app-1.0.10000"):
        (tmp_path / v / "Discord.exe").write_bytes(b"")
    assert winapi.latest_app_exe("stable", tmp_path) == tmp_path / "app-1.0.10000" / "Discord.exe"
    assert winapi.latest_app_exe("stable", tmp_path / "missing") is None
