"""Which Discord the background client is: paths, process names, the guard against taking over the
user's own client, and switching. Everything below `FakeOS` is fake: no real process, window or
desktop is looked at, and the real code from `psutil.process_iter` upwards is what's tested."""
import asyncio
import json
import ntpath
import time
from types import SimpleNamespace

import psutil
import pytest
import win32gui

from connor.hub import Hub
from connor.modules.discord.bridge import client, service, winapi
from connor.modules.discord.common import title_matches
from bridge_fakes import FakeBackend, FakeDiscord, settings_ns

ALL = ["stable", "ptb", "canary"]
FLAG = "--force-renderer-accessibility"
LOCAL = r"C:\Users\u\AppData\Local"


def exe_of(build):
    b = winapi.build_of(build)
    return rf"{LOCAL}\{b.folder}\app-1.0.5\{b.exe}"


def others(build):
    return [b for b in ALL if b != build]


class FakeProc:
    def __init__(self, fake_os, pid, exe, args):
        self.os, self.pid, self._exe, self._args = fake_os, pid, exe, list(args)
        self.info = {"exe": exe, "name": ntpath.basename(exe)}

    def cmdline(self):
        return [self._exe, *self._args]

    def exe(self):
        return self._exe

    def kill(self):
        self.os.killed.append(self._exe)
        self.os.procs.remove(self)
        for desk in (self.os.hidden, self.os.default):
            for h in [h for h, w in self.os.windows.items() if h in desk and w[2] == self.pid]:
                desk.remove(h)


class FakeOS:
    """Processes, windows and the two desktops."""

    def __init__(self):
        self.procs, self.killed, self.launched = [], [], []
        self.windows, self.hidden, self.default = {}, [], []
        self._next = 1000

    def run(self, build, args=(), desktop="default", window=True, title="Friends - Discord"):
        """A client of that build: its main process, a renderer, and a window on that desktop."""
        self._next += 10
        exe = exe_of(build) if build in ALL else build
        main = FakeProc(self, self._next, exe, args)
        self.procs += [main, FakeProc(self, self._next + 1, exe, ["--type=renderer"])]
        if window and desktop:
            self.windows[self._next + 2] = (title, "Chrome_WidgetWin_1", main.pid, exe)
            (self.hidden if desktop == "hidden" else self.default).append(self._next + 2)
        return main

    def running(self, build):
        return [p for p in self.procs if winapi.is_build_exe(p.exe(), build)]

    def launch(self, exe, args, desktop):
        self.launched.append((str(exe), list(args), desktop))
        return self.run(str(exe), args, "hidden" if desktop else "default").pid


class FakeDesktop:
    def __init__(self, fake_os):
        self.os = fake_os

    def open(self):
        return 1

    def windows(self):
        return list(self.os.hidden)


@pytest.fixture
def fake_os(monkeypatch, tmp_path):
    """Nothing real from here on: processes, launching, windows, desktops and the install folder."""
    os_ = FakeOS()
    monkeypatch.setattr(psutil, "process_iter", lambda attrs=None: list(os_.procs))
    monkeypatch.setattr(psutil, "wait_procs", lambda procs, timeout=None: ([], []))
    monkeypatch.setattr(winapi, "launch", os_.launch)
    monkeypatch.setattr(winapi, "window_info", lambda h: os_.windows.get(h, ("", "", 0, "")))
    monkeypatch.setattr(winapi, "top_level_windows", lambda: list(os_.default))
    monkeypatch.setattr(winapi, "default_desktop_windows", lambda: list(os_.default))
    monkeypatch.setattr(winapi, "HiddenDesktop", lambda *a, **k: FakeDesktop(os_))
    monkeypatch.setattr(win32gui, "IsWindowVisible", lambda h: True)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    os_.root = tmp_path
    for b in ALL:
        install(os_, b)
    return os_


def install(os_, build, version="app-1.0.5"):
    b = winapi.build_of(build)
    d = os_.root / b.folder / version
    d.mkdir(parents=True, exist_ok=True)
    (d / b.exe).write_bytes(b"")


def make_core(bridge="background", build=None):
    disc = SimpleNamespace(bridge=bridge, friends=[SimpleNamespace(name="tomfox")], bridge_poll_s=0.05,
                           bridge_typing_cps=1000.0, bridge_park_after_s=120.0)
    if build is not None:
        disc.bridge_build = build
    settings = settings_ns(disc)
    settings.hooks = []
    settings.on_change = settings.hooks.append
    return SimpleNamespace(hub=Hub(), settings=settings), disc


def fake_client():
    f = FakeDiscord()
    f.add_dm("tomfox", "tomfox", [])
    return f


def bridge(core):
    core.hub.bind_loop(asyncio.get_running_loop())
    return service.DiscordBridge(core, make_backend=lambda: FakeBackend(fake_client()))


def change(core):
    for hook in core.settings.hooks:
        hook(None, {"modules"})


async def until(pred, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        await asyncio.sleep(0.02)
    return False


def own_text(build):
    return f"{winapi.build_of(build).label} is open as your own client: pick another build for the background client"


def launched_builds(os_):
    return [next(b for b in ALL if winapi.is_build_exe(exe, b)) for exe, _a, _d in os_.launched]


def test_the_helpers_see_what_was_launched(fake_os):
    """They once compared against a path launched clients don't have, so "closed" always looked true."""
    fake_os.launch(winapi.latest_app_exe("ptb"), [FLAG], winapi.DESKTOP_NAME)
    assert len(fake_os.running("ptb")) == 2 and launched_builds(fake_os) == ["ptb"]


# ------------------------------------------------------------------ paths and process names
@pytest.mark.parametrize("build", ALL)
def test_exe_path_matches_its_build_and_no_other(build):
    assert winapi.is_build_exe(exe_of(build), build) is True
    for other in others(build):
        assert winapi.is_build_exe(exe_of(other), build) is False
        # another build's folder with this build's exe name, and the reverse
        b, o = winapi.build_of(build), winapi.build_of(other)
        assert winapi.is_build_exe(rf"{LOCAL}\{o.folder}\app-1.0.5\{b.exe}", build) is False
        assert winapi.is_build_exe(rf"{LOCAL}\{b.folder}\app-1.0.5\{o.exe}", build) is False
    assert winapi.is_build_exe(rf"{LOCAL}\{winapi.build_of(build).folder}\Update.exe", build) is False
    assert winapi.is_build_exe("", build) is False


@pytest.mark.parametrize("build", ALL)
def test_a_windows_user_name_doesnt_change_the_answer(build):
    b = winapi.build_of(build)
    for user in ("canaryfan", "ptbuser", "development"):
        assert winapi.is_build_exe(rf"C:\Users\{user}\AppData\Local\{b.folder}\app-1.0.5\{b.exe}", build) is True


@pytest.mark.parametrize("build", ALL)
def test_newest_install_of_the_build(fake_os, build):
    install(fake_os, build, "app-1.0.10000")
    b = winapi.build_of(build)
    assert winapi.latest_app_exe(build) == fake_os.root / b.folder / "app-1.0.10000" / b.exe


def test_installed_builds_says_which(fake_os, tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "empty"))
    assert [(b["id"], b["installed"], b["version"]) for b in winapi.installed_builds()] == [
        ("stable", False, ""), ("ptb", False, ""), ("canary", False, "")]
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    assert [(b["id"], b["installed"], b["version"]) for b in winapi.installed_builds()] == [
        ("stable", True, "app-1.0.5"), ("ptb", True, "app-1.0.5"), ("canary", True, "app-1.0.5")]


@pytest.mark.parametrize("build", ALL)
def test_processes_and_killing_stay_inside_the_build(fake_os, build):
    mains = {b: fake_os.run(b) for b in ALL}
    assert winapi.main_process(build) is mains[build]
    assert {p.exe() for p in winapi.build_processes(build)} == {exe_of(build)}
    assert winapi.kill_build(build) == 2
    assert set(fake_os.killed) == {exe_of(build)}
    for other in others(build):
        assert len(fake_os.running(other)) == 2


@pytest.mark.parametrize("build", ALL)
def test_main_window_is_only_that_builds(fake_os, build):
    for b in others(build):
        fake_os.run(b, title="Friends - Discord")
    assert winapi.find_main_window(fake_os.default, build) is None
    assert winapi.has_window(fake_os.default, build) is False
    fake_os.run(build, title="Discord Updater")
    assert winapi.find_main_window(fake_os.default, build) is None      # the updater isn't it
    assert winapi.has_window(fake_os.default, build) is True


@pytest.mark.parametrize("title", ["Discord", "Discord PTB", "Discord Canary", "Friends - Discord",
                                   "@tomfox - Discord PTB", "book club - Discord Canary"])
def test_main_window_titles(fake_os, title):
    fake_os.run("ptb", title="A loading splash")
    fake_os.run("ptb", title=title)
    assert winapi.window_info(winapi.find_main_window(fake_os.default, "ptb"))[0] == title


@pytest.mark.parametrize("title,name", [("@tomfox - Discord", "tomfox"), ("@tomfox - Discord PTB", "tomfox"),
                                        ("@tomfox - Discord Canary", "tomfox"), ("Friends - Discord PTB", None),
                                        ("@x - Discord PTB - Discord", "x - Discord PTB")])
def test_dm_title_under_each_build(title, name):
    assert client.title_channel(title) == name


@pytest.mark.parametrize("title", ["@tomfox - Discord", "@tomfox - Discord PTB", "@tomfox - Discord Canary"])
def test_title_matches_under_each_build(title):
    assert title_matches(title, "tomfox") is True


# ------------------------------------------------------------------ the setting
def test_setting_defaults_to_stable_and_takes_the_three(tmp_path):
    from pydantic import ValidationError
    from connor.config import Settings, SettingsStore
    from connor.modules.discord.settings import DiscordSettings
    assert Settings().modules.section("discord").bridge_build == "stable"
    for b in ALL:
        assert DiscordSettings(bridge_build=b).bridge_build == b
    with pytest.raises(ValidationError):
        DiscordSettings(bridge_build="development")
    p = tmp_path / "settings.json"
    p.write_text(json.dumps({"discord": {"bridge": "background"}}), encoding="utf-8")    # saved before this setting
    assert SettingsStore(p).s.modules.section("discord").bridge_build == "stable"


@pytest.mark.parametrize("build", ALL)
def test_starts_the_chosen_build_hidden_with_the_flag(fake_os, build):
    async def go():
        core, _ = make_core(build=build)
        b = bridge(core)
        st = await b.start_bridge()
        try:
            assert st["mode"] == "hidden" and st["build"] == build and st["own_client"] == ""
            assert st["build_label"] == winapi.build_of(build).label
            assert fake_os.launched == [(str(fake_os.root / winapi.build_of(build).folder / "app-1.0.5" / winapi.build_of(build).exe),
                                         [FLAG], winapi.DESKTOP_NAME)]
            assert st["version"] == "app-1.0.5"
            await b.stop_bridge()
            assert set(fake_os.killed) == {str(fake_os.root / winapi.build_of(build).folder / "app-1.0.5" / winapi.build_of(build).exe)}
            assert len(fake_os.procs) == 0
        finally:
            await b.stop_bridge()
    asyncio.run(go())


def test_no_setting_means_stable(fake_os):
    async def go():
        core, _ = make_core()
        b = bridge(core)
        try:
            assert (await b.start_bridge())["build"] == "stable"
            assert launched_builds(fake_os) == ["stable"]
        finally:
            await b.stop_bridge()
    asyncio.run(go())


@pytest.mark.parametrize("build", ALL)
def test_a_build_that_isnt_installed_says_where_to_get_it(fake_os, tmp_path, monkeypatch, build):
    async def go():
        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "nothing"))
        core, _ = make_core(build=build)
        b = bridge(core)
        st = await b.start_bridge()
        assert st["mode"] == "error" and fake_os.launched == []
        assert f"{winapi.build_of(build).label} is not installed: get it from discord.com" in st["last_error"]
    asyncio.run(go())


# ------------------------------------------------------------------ the guard: the user's own client
@pytest.mark.parametrize("build", ALL)
@pytest.mark.parametrize("takeover", [True, False])
def test_own_client_open_nothing_is_started_or_closed(fake_os, build, takeover):
    async def go():
        core, _ = make_core(build=build)
        fake_os.run(build)                                  # the user's: no flag, on their desktop
        b = bridge(core)
        st = await b.start_bridge(takeover=takeover)
        assert st["mode"] == "error" and st["own_client"] == own_text(build) and st["last_error"] == own_text(build)
        assert st["running"] is False
        assert fake_os.launched == [] and fake_os.killed == []
    asyncio.run(go())


@pytest.mark.parametrize("build", ALL)
def test_own_client_is_safe_from_every_way_out_of_the_error(fake_os, build):
    """The error state used to count as "ours to close", so turning the setting off would have closed it."""
    async def go():
        core, _ = make_core(build=build)
        fake_os.run(build)
        b = bridge(core)
        await b.start_bridge()
        await b.stop_bridge()
        assert b.status["mode"] == "stopped" and b.status["own_client"] == ""
        await b.start_bridge()
        await b.stop()                                       # Connor closing
        await b.start_bridge()
        st = await b.hide()
        assert st["own_client"] == own_text(build)
        st = await b.show()                                  # logging in would take it over
        assert st["mode"] == "error" and st["own_client"] == own_text(build)
        assert fake_os.launched == [] and fake_os.killed == []
        assert len(fake_os.running(build)) == 2
    asyncio.run(go())


@pytest.mark.parametrize("build", ALL)
def test_own_client_in_the_tray_counts_too(fake_os, build):
    async def go():
        core, _ = make_core(build=build)
        fake_os.run(build, window=False)                     # no window at all: not provably ours
        b = bridge(core)
        assert (await b.start_bridge())["own_client"] == own_text(build)
        assert fake_os.killed == []
    asyncio.run(go())


@pytest.mark.parametrize("build", ALL)
def test_a_send_with_own_client_open_fails_with_the_reason(fake_os, build):
    async def go():
        core, _ = make_core(build=build)
        fake_os.run(build)
        b = bridge(core)
        assert await b.send("tomfox", "hi") is False
        assert b.status["last_error"].endswith(own_text(build) + ". Nothing was sent.")
        assert b.readiness() == "error" and fake_os.killed == [] and fake_os.launched == []
    asyncio.run(go())


@pytest.mark.parametrize("build", ALL)
def test_another_builds_own_client_doesnt_block_and_stays_untouched(fake_os, build):
    async def go():
        core, _ = make_core(build=build)
        for other in others(build):
            fake_os.run(other)
        b = bridge(core)
        try:
            assert (await b.start_bridge())["mode"] == "hidden"
            assert launched_builds(fake_os) == [build]
        finally:
            await b.stop_bridge()
        assert set(fake_os.killed) == {str(fake_os.root / winapi.build_of(build).folder / "app-1.0.5" / winapi.build_of(build).exe)}
        for other in others(build):
            assert len(fake_os.running(other)) == 2
    asyncio.run(go())


def test_owners_setup_stable_chosen_canary_open_as_their_own(fake_os):
    """Above all: with the default choice, the owner's Canary is never looked at as a candidate."""
    async def go():
        core, _ = make_core(build="stable")
        fake_os.run("canary")
        b = bridge(core)
        await b.start_bridge()
        await b.show()
        await b.hide()
        await b.stop_bridge()
        assert launched_builds(fake_os) == ["stable", "stable", "stable"]
        assert len(fake_os.running("canary")) == 2
        assert all(not winapi.is_build_exe(k, "canary") for k in fake_os.killed)
    asyncio.run(go())


# ------------------------------------------------------------------ the bridge's own clients still work
@pytest.mark.parametrize("build", ALL)
def test_its_own_hidden_client_is_attached_to(fake_os, build):
    async def go():
        core, _ = make_core(build=build)
        kept = fake_os.run(build, [FLAG], "hidden")          # bridge_keep_running, Connor restarted
        b = bridge(core)
        try:
            st = await b.start_bridge()
            assert st["mode"] == "hidden" and st["pid"] == kept.pid and st["version"] == "app-1.0.5"
            assert fake_os.launched == [] and fake_os.killed == []
        finally:
            await b.stop_bridge(close_client=False)
    asyncio.run(go())


@pytest.mark.parametrize("build", ALL)
def test_hidden_client_without_the_flag_is_restarted_with_it(fake_os, build):
    """Discord's updater restarting it on the hidden desktop: it's ours though the flag is gone."""
    async def go():
        core, _ = make_core(build=build)
        fake_os.run(build, [], "hidden")
        b = bridge(core)
        try:
            st = await b.start_bridge()
            assert st["mode"] == "hidden" and st["own_client"] == ""
            assert launched_builds(fake_os) == [build] and len(fake_os.killed) == 2
        finally:
            await b.stop_bridge()
    asyncio.run(go())


def test_takeover_false_still_refuses_its_own_leftover(fake_os):
    async def go():
        core, _ = make_core(build="ptb")
        fake_os.run("ptb", [], "hidden")
        b = bridge(core)
        st = await b.start_bridge(takeover=False)
        assert st["mode"] == "error" and st["own_client"] == ""
        assert "Discord PTB is already running outside the bridge" in st["last_error"]
        assert fake_os.killed == [] and fake_os.launched == []
    asyncio.run(go())


def test_a_flagged_client_left_on_screen_is_the_bridges(fake_os):
    """Connor went down while it was shown: only the bridge starts it with that flag."""
    async def go():
        core, _ = make_core(build="ptb")
        fake_os.run("ptb", [FLAG], "default")
        b = bridge(core)
        try:
            st = await b.start_bridge()
            assert st["mode"] == "hidden" and launched_builds(fake_os) == ["ptb"] and len(fake_os.killed) == 2
        finally:
            await b.stop_bridge()
    asyncio.run(go())


@pytest.mark.parametrize("build", ALL)
def test_show_then_hide_works_for_each_build(fake_os, build):
    async def go():
        core, _ = make_core(build=build)
        b = bridge(core)
        try:
            await b.start_bridge()
            st = await b.show()
            assert st["mode"] == "visible" and fake_os.launched[-1][2] is None and st["desktop"] == "Default"
            st = await b.hide()
            assert st["mode"] == "hidden" and fake_os.launched[-1][2] == winapi.DESKTOP_NAME
            assert launched_builds(fake_os) == [build] * 3
            assert b._shown is False
        finally:
            await b.stop_bridge()
    asyncio.run(go())


@pytest.mark.parametrize("build", ALL)
def test_shown_client_that_restarted_itself_is_still_the_bridges(fake_os, build):
    """A first login often updates: Discord comes back on the user's desktop, new pid, no flag."""
    async def go():
        core, _ = make_core(build=build)
        b = bridge(core)
        try:
            await b.show()
            for p in list(fake_os.procs):
                p.kill()
            fake_os.killed.clear()
            fake_os.run(build)
            st = await b.hide()
            assert st["mode"] == "hidden" and st["own_client"] == "" and len(fake_os.killed) == 2
        finally:
            await b.stop_bridge()
    asyncio.run(go())


def test_after_show_is_over_a_new_client_is_the_users_again(fake_os):
    async def go():
        core, _ = make_core(build="ptb")
        b = bridge(core)
        await b.show()
        await b.stop_bridge()
        fake_os.killed.clear()
        fake_os.run("ptb")
        assert (await b.start_bridge())["own_client"] == own_text("ptb")
        assert fake_os.killed == []
    asyncio.run(go())


# ------------------------------------------------------------------ the guard while running
def test_own_client_opened_after_ours_went_stops_the_bridge_not_the_client(fake_os):
    async def go():
        core, _ = make_core(build="ptb")
        b = bridge(core)
        await b.start_bridge()
        try:
            for p in list(fake_os.procs):
                p.kill()
            fake_os.killed.clear()
            fake_os.run("ptb")                               # opened by hand
            launched = len(fake_os.launched)
            await asyncio.to_thread(b._maybe_relaunch)
            assert b.status["mode"] == "error" and b.status["own_client"] == own_text("ptb")
            assert len(fake_os.launched) == launched and fake_os.killed == []
        finally:
            await b.stop_bridge()
        assert fake_os.killed == []
    asyncio.run(go())


def test_discord_restarting_itself_with_no_window_yet_isnt_called_the_users(fake_os):
    async def go():
        core, _ = make_core(build="ptb")
        b = bridge(core)
        await b.start_bridge()
        try:
            for p in list(fake_os.procs):
                p.kill()
            fake_os.run("ptb", window=False)
            await asyncio.to_thread(b._maybe_relaunch)
            assert b.status["mode"] == "hidden" and b.status["own_client"] == ""
        finally:
            await b.stop_bridge(close_client=False)
    asyncio.run(go())


def test_relaunch_after_a_crash_is_the_chosen_build(fake_os):
    async def go():
        core, _ = make_core(build="canary")
        b = bridge(core)
        await b.start_bridge()
        try:
            for p in list(fake_os.procs):
                p.kill()
            await asyncio.to_thread(b._maybe_relaunch)
            assert launched_builds(fake_os) == ["canary", "canary"]
            assert b.status["mode"] == "hidden"
        finally:
            await b.stop_bridge()
    asyncio.run(go())


# ------------------------------------------------------------------ switching
@pytest.mark.parametrize("old,new", [("stable", "ptb"), ("ptb", "canary"), ("canary", "stable")])
def test_switching_closes_the_old_and_runs_the_new_with_the_setting_on(fake_os, old, new):
    async def go():
        core, disc = make_core(build=old)
        b = bridge(core)
        await b.start()
        try:
            assert await until(lambda: b.status["mode"] == "hidden")
            third = next(x for x in ALL if x not in (old, new))
            fake_os.run(third)                               # someone's own client, off to the side
            disc.bridge_build = new
            change(core)
            assert await until(lambda: b.status["build"] == new and b.status["mode"] == "hidden")
            assert launched_builds(fake_os) == [old, new]
            assert len(fake_os.running(old)) == 0 and len(fake_os.running(new)) == 2 and len(fake_os.running(third)) == 2
            assert len(fake_os.killed) == 2 and all(winapi.is_build_exe(k, old) for k in fake_os.killed)
        finally:
            await b.stop()
    asyncio.run(go())


def test_switching_with_the_setting_off_waits_for_the_next_send(fake_os):
    async def go():
        core, disc = make_core(bridge="off", build="stable")
        b = bridge(core)
        await b.start()
        try:
            await b.start_bridge()                           # started for this session by a send
            disc.bridge_build = "ptb"
            change(core)
            assert await until(lambda: b.status["build"] == "ptb" and b.status["mode"] == "stopped")
            assert launched_builds(fake_os) == ["stable"] and len(fake_os.running("stable")) == 0
            assert len(fake_os.running("ptb")) == 0
            assert await b.ensure_ready(start=True) == "ready"
            assert launched_builds(fake_os) == ["stable", "ptb"]
        finally:
            await b.stop()
    asyncio.run(go())


def test_switching_to_a_build_open_as_your_own_says_so_and_closes_only_the_old(fake_os):
    async def go():
        core, disc = make_core(build="stable")
        b = bridge(core)
        await b.start()
        try:
            assert await until(lambda: b.status["mode"] == "hidden")
            fake_os.run("canary")
            disc.bridge_build = "canary"
            change(core)
            assert await until(lambda: b.status["own_client"] == own_text("canary"))
            assert b.status["mode"] == "error" and b.status["build"] == "canary"
            assert len(fake_os.running("canary")) == 2 and len(fake_os.running("stable")) == 0
            assert launched_builds(fake_os) == ["stable"]
            # and picking one that's free recovers, with the own client still alone
            disc.bridge_build = "ptb"
            change(core)
            assert await until(lambda: b.status["build"] == "ptb" and b.status["mode"] == "hidden")
            assert b.status["own_client"] == "" and len(fake_os.running("canary")) == 2
        finally:
            await b.stop()
    asyncio.run(go())


def test_switching_away_and_straight_back_changes_nothing(fake_os):
    async def go():
        core, disc = make_core(build="stable")
        b = bridge(core)
        await b.start()
        try:
            assert await until(lambda: b.status["mode"] == "hidden")
            disc.bridge_build = "ptb"
            change(core)
            disc.bridge_build = "stable"
            change(core)
            await asyncio.sleep(0.2)
            assert b.status["build"] == "stable" and b.status["mode"] == "hidden"
            assert launched_builds(fake_os) == ["stable"] and fake_os.killed == []
        finally:
            await b.stop()
    asyncio.run(go())


def test_another_setting_changing_doesnt_touch_the_client(fake_os):
    async def go():
        core, disc = make_core(build="ptb")
        b = bridge(core)
        await b.start()
        try:
            assert await until(lambda: b.status["mode"] == "hidden")
            disc.bridge_poll_s = 0.1
            change(core)
            await asyncio.sleep(0.2)
            assert launched_builds(fake_os) == ["ptb"] and fake_os.killed == []
        finally:
            await b.stop()
    asyncio.run(go())


def test_switching_forgets_what_was_known_about_the_old_client(fake_os):
    async def go():
        core, disc = make_core(bridge="off", build="stable")
        b = bridge(core)
        await b.start()
        try:
            await b.start_bridge()
            assert b.status["account"] and b.status["logged_in"] is True
            b._seen["tomfox"] = 123
            disc.bridge_build = "ptb"
            change(core)
            assert await until(lambda: b.status["build"] == "ptb")
            assert b.status["account"] == {} and b.status["logged_in"] is None and b._seen == {}
        finally:
            await b.stop()
    asyncio.run(go())


def test_a_setting_changed_while_stopped_is_taken_up_at_the_next_start(fake_os):
    async def go():
        core, disc = make_core(bridge="off", build="stable")
        b = bridge(core)                                     # hooks not installed: a start is what follows it
        disc.bridge_build = "ptb"
        try:
            assert (await b.show())["build"] == "ptb"
            assert launched_builds(fake_os) == ["ptb"]
        finally:
            await b.stop_bridge()
    asyncio.run(go())


def test_a_setting_changed_while_running_doesnt_lose_track_of_the_running_client(fake_os):
    """Show before the switch has gone through closes what is running, not what was picked."""
    async def go():
        core, disc = make_core(bridge="off", build="stable")
        b = bridge(core)
        await b.start_bridge()
        disc.bridge_build = "ptb"
        st = await b.show()
        try:
            assert st["build"] == "stable" and launched_builds(fake_os) == ["stable", "stable"]
        finally:
            await b.stop_bridge()
        assert len(fake_os.running("stable")) == 0
    asyncio.run(go())


def test_a_client_of_another_build_left_hidden_is_closed_at_the_next_start(fake_os):
    async def go():
        core, _ = make_core(build="ptb")
        fake_os.run("stable", [FLAG], "hidden")              # bridge_keep_running, then the choice changed
        fake_os.run("canary")                                # on their desktop: not ours to close
        b = bridge(core)
        try:
            assert (await b.start_bridge())["mode"] == "hidden"
            assert len(fake_os.running("stable")) == 0 and len(fake_os.running("canary")) == 2
        finally:
            await b.stop_bridge()
    asyncio.run(go())


def test_lists_go_with_the_build_and_stable_keeps_its_file_names(fake_os):
    core, _ = make_core(build="stable")
    core.settings.on_change = None
    b = service.DiscordBridge(core, make_backend=None, launcher=None)
    assert (b.gif_cache_path.name, b.gif_partial_path.name, b.groups_path.name) == (
        "discord_favorite_gifs.json", "discord_favorite_gifs.partial.json", "discord_groups.json")
    core2, _ = make_core(build="ptb")
    b2 = service.DiscordBridge(core2, make_backend=None, launcher=None)
    assert (b2.gif_cache_path.name, b2.gif_partial_path.name, b2.groups_path.name) == (
        "discord_favorite_gifs_ptb.json", "discord_favorite_gifs_ptb.partial.json", "discord_groups_ptb.json")


# ------------------------------------------------------------------ what the picker gets
def test_builds_for_the_picker(fake_os, tmp_path):
    async def go():
        import shutil
        shutil.rmtree(tmp_path / "DiscordPTB")
        core, _ = make_core(build="stable")
        fake_os.run("canary")                                # open as their own
        b = bridge(core)
        got = await core.hub.handlers["discord_bridge.builds"](None, None)
        assert got["selected"] == "stable" and got["active"] == "stable"
        assert [(x["id"], x["installed"], x["own"]) for x in got["builds"]] == [
            ("stable", True, False), ("ptb", False, False), ("canary", True, True)]
        assert "discord_bridge.builds" in core.hub.handlers
        await b.start_bridge()
        try:
            got = await core.hub.handlers["discord_bridge.builds"](None, None)
            assert [x["own"] for x in got["builds"]] == [False, False, True]    # its own running one isn't
        finally:
            await b.stop_bridge()
    asyncio.run(go())


def test_builds_never_looks_at_processes_with_a_fake_client(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(psutil, "process_iter", lambda attrs=None: pytest.fail("looked at real processes"))
    core, _ = make_core()
    b = service.DiscordBridge(core, make_backend=lambda: None, launcher=lambda d, fl: None)
    assert [x["own"] for x in b.builds()["builds"]] == [False, False, False]
