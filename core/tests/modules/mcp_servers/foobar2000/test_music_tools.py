"""foobar2000 integration (mcp_servers) against the fake foo_ai server: play modes only touch
Connor's playlist, ambiguity asks, destructive raw calls are confirm-gated, foobar-not-running
paths, one connection owned by the mcp_servers server entry."""
from __future__ import annotations

import asyncio

import pytest

from connor.modules.mcp_servers.integrations.foobar2000.service import MSG_NOT_INSTALLED, MSG_NOT_RUNNING, MSG_SERVER_OFF, FoobarService

from .conftest import GUID_USER1, GUID_USER2, FakeFooServer, call, free_port, make_service, text_of


def own(foo):
    return foo.state.by_name("Connor")


def snapshot_user(foo):
    return {p["guid"]: list(p["items"]) for p in foo.state.playlists if p["name"] != "Connor"}


def assert_clears_only_connor(foo):
    g = own(foo)["guid"]
    for name, args, active in foo.state.calls:
        if name in ("remove_all_tracks", "remove_tracks", "move_tracks"):
            assert active == g, f"{name} ran while {active} was active"


# --------------------------------------------------------------------------- music_play
async def test_play_track_now_creates_connor_playlist_and_leaves_user_playlists(core, svc, foo):
    before = snapshot_user(foo)
    res = await call(core, "music_play", query="Bohemian Rhapsody")
    assert text_of(res).startswith("Playing Bohemian Rhapsody by Queen."), text_of(res)
    pl = own(foo)
    assert pl is not None and pl["items"] == ["file://E:\\m\\Queen - Bohemian Rhapsody.flac"]
    assert foo.state.playing == pl["guid"] and foo.state.now == (pl["guid"], 0) and foo.state.is_playing
    assert snapshot_user(foo) == before
    assert_clears_only_connor(foo)
    kind, card = core.hub.cards[-1]
    assert kind == "music_track" and card["title"] == "Bohemian Rhapsody" and card["state"] == "playing"
    assert {"title", "artist", "album", "state"} <= set(card)


async def test_play_now_replaces_previous_connor_queue(core, svc, foo):
    await call(core, "music_play", query="Bohemian Rhapsody")
    await call(core, "music_play", query="Around the World")
    assert own(foo)["items"] == ["file://E:\\m\\Daft Punk - Around the World.mp3"]
    assert len([p for p in foo.state.playlists if p["name"] == "Connor"]) == 1       # reused, not recreated
    assert_clears_only_connor(foo)


async def test_song_by_artist_and_artist_collection(core, svc, foo):
    res = await call(core, "music_play", query="Hello by Adele")
    assert "Hello by Adele" in text_of(res) and own(foo)["items"] == ["file://E:\\m\\Adele - Hello.mp3"]
    res = await call(core, "music_play", query="some Daft Punk", shuffle=False)
    t = text_of(res)
    assert t.startswith("Playing Daft Punk (3 tracks)"), t
    assert len(own(foo)["items"]) == 3 and all("Daft Punk -" in p for p in own(foo)["items"])


async def test_untagged_file_found_by_file_name(core, svc, foo):
    res = await call(core, "music_play", query="Fiona Coyne")
    assert "Fiona Coyne by Skylar Spence" in text_of(res)
    assert own(foo)["items"] == ["file://E:\\m\\untagged\\Skylar Spence - Fiona Coyne.mp3"]


async def test_next_inserts_after_current_and_add_appends(core, svc, foo):
    await call(core, "music_play", query="Discovery", kind="album")            # 2 tracks, in order
    g = own(foo)["guid"]
    assert foo.state.now == (g, 0)
    res = await call(core, "music_play", query="Killer Queen", mode="next")
    assert text_of(res).startswith("Up next: Killer Queen by Queen.")
    assert own(foo)["items"][1] == "file://E:\\m\\Queen - Killer Queen.flac"
    foo.state.active = GUID_USER2                                           # user is looking at another playlist
    res = await call(core, "music_play", query="Stand by Me", mode="add")
    assert text_of(res).startswith("Added Stand by Me by Ben E. King to the queue.")
    assert own(foo)["items"][-1] == "file://E:\\m\\Ben E. King - Stand by Me.mp3"
    assert foo.state.active == GUID_USER2                                   # view restored
    assert foo.state.now == (g, 0)                                          # playback untouched
    assert "remove_all_tracks" not in foo.state.tool_names()[-12:]


async def test_next_while_user_playlist_plays_never_edits_it(core, svc, foo):
    foo.state.active = foo.state.playing = GUID_USER2
    foo.state.now, foo.state.is_playing = (GUID_USER2, 1), True
    before = snapshot_user(foo)
    res = await call(core, "music_play", query="Killer Queen", mode="next")
    assert "Another playlist is playing" in text_of(res)
    assert snapshot_user(foo) == before and foo.state.playing == GUID_USER2
    assert own(foo)["items"] == ["file://E:\\m\\Queen - Killer Queen.flac"]
    assert_clears_only_connor(foo)


async def test_ambiguous_title_asks_and_plays_nothing(core, svc, foo):
    res = await call(core, "music_play", query="Hello")
    t = text_of(res)
    assert "Did you mean" in t and "Hello by Adele" in t and "Hello by Lionel Richie" in t
    assert "add_tracks" not in foo.state.tool_names() and "play_at_index" not in foo.state.tool_names()


async def test_misheard_artist_resolved_by_sound(core, svc, foo):
    res = await call(core, "music_play", query="daft punks", shuffle=False)
    t = text_of(res)
    assert t.startswith("Playing Daft Punk ("), t
    assert "(Heard 'daft punks'.)" in t


async def test_missing_song_is_not_swapped_for_a_lookalike(core, svc, foo):
    from .conftest import T
    foo.state.library = [T("file://E:\\m\\Michael Wyckoff - Bone Rhapsody.mp3", "Michael Wyckoff", "Bone Rhapsody"),
                         T("file://E:\\m\\x.mp3", "$werve", "MOST WANTED", comment="hello from the producer"),
                         T("file://E:\\m\\y.mp3", "DARKWOLE", "UNDERGROUND 2", comment="hello again")]
    res = await call(core, "music_play", query="Bohemian Rhapsody")
    assert "Did you mean" in text_of(res) and "Bone Rhapsody by Michael Wyckoff" in text_of(res)
    # 'hello' only appears in hidden comment tags: that's not a match
    res = await call(core, "music_play", query="Hello")
    assert "Nothing in the foobar2000 library matches" in text_of(res)
    assert "add_tracks" not in foo.state.tool_names()


async def test_unknown_music_and_unclear_mishearing(core, svc, foo):
    res = await call(core, "music_play", query="zzqx blorp")
    assert "Nothing in the foobar2000 library matches" in text_of(res)
    assert "add_tracks" not in foo.state.tool_names()


# --------------------------------------------------------------------------- playlists / search / status
async def test_play_user_playlist_by_fuzzy_name(core, svc, foo):
    before = snapshot_user(foo)
    res = await call(core, "music_play_playlist", name="my chill vibe playlist")
    assert text_of(res).startswith("Playing your playlist Chill Vibes."), text_of(res)
    assert foo.state.playing == GUID_USER1 and foo.state.now == (GUID_USER1, 0)
    assert snapshot_user(foo) == before
    res = await call(core, "music_play_playlist", name="road trip")
    assert "No foobar2000 playlist matches" in text_of(res)


async def test_search_lists_without_playing(core, svc, foo):
    res = await call(core, "music_search", query="queen")
    t = text_of(res)
    assert t.startswith("3 matches for 'queen'") and "Queen – Bohemian Rhapsody (A Night at the Opera)" in t
    assert "file://" not in t and "play_at_index" not in foo.state.tool_names()
    assert core.hub.kinds()[-1] == "list"


async def test_now_playing_pause_resume_and_skip(core, svc, foo):
    res = await call(core, "music_now_playing")
    assert "isn't playing anything" in text_of(res)
    await call(core, "music_play", query="Discovery", kind="album")
    res = await call(core, "music_now_playing")
    assert text_of(res).startswith("Playing: One More Time by Daft Punk, from Discovery (0:12 of 3:20).")
    assert core.hub.cards[-1][1]["position"] == "0:12"
    assert text_of(await call(core, "music_playback", action="pause")).startswith("Paused: One More Time")
    assert foo.state.is_playing is False
    assert text_of(await call(core, "music_playback", action="toggle")).startswith("Resumed: One More Time")
    res = await call(core, "music_playback", action="next")                 # inside Connor's playlist: by index
    assert text_of(res) == "Now playing Aerodynamic by Daft Punk."
    res = await call(core, "music_playback", action="next")
    assert "last song" in text_of(res)
    res = await call(core, "music_playback", action="previous")
    assert text_of(res) == "Now playing One More Time by Daft Punk."


async def test_volume(core, svc, foo):
    assert text_of(await call(core, "music_volume")) == "foobar2000 volume 56% (-10.0 dB)."
    res = await call(core, "music_volume", level="up")
    assert foo.state.volume_db == pytest.approx(-7.0) and "-> 67%" in text_of(res)
    await call(core, "music_volume", level="50%")
    assert foo.state.volume_db == pytest.approx(-12.04, abs=0.01)
    await call(core, "music_volume", mute="on")
    assert foo.state.muted is True
    await call(core, "music_volume", mute="on")                            # already muted: no toggle
    assert foo.state.muted is True
    await call(core, "music_volume", level="up")                           # turning it up unmutes
    assert foo.state.muted is False


async def test_status_command_and_library_words(core, svc, foo):
    st = await core.hub.commands["music.status"]({}, None)
    assert st["state"] == "connected" and st["connected"] and st["server"]["name"] == "foo_ai"
    r = await core.hub.commands["music.test"]({}, None)
    assert r["ok"] and r["library_tracks"] == 13 and r["volume_db"] == -10.0
    await svc.library()
    for _ in range(50):
        if svc.artist_words():
            break
        await asyncio.sleep(0.02)
    words = svc.artist_words()
    assert words[0] in ("Queen", "Daft Punk") and len(words) <= 30
    # cached on disk: a new service knows them before connecting
    assert FoobarService(svc.ictx).artist_words() == words


# --------------------------------------------------------------------------- foobar_raw confirm gating
async def test_raw_delete_and_rename_need_confirmation(core, svc, foo):
    core.hub.confirm_answer = False
    res = await call(core, "foobar_raw", tool="delete_playlist", arguments={"playlist_guid": GUID_USER2})
    assert "declined" in text_of(res) and foo.state.pl(GUID_USER2) is not None
    assert "Workout Mix" in core.hub.confirms[-1][1]
    core.hub.confirm_answer = True
    await call(core, "foobar_raw", tool="delete_playlist", arguments={"playlist_guid": GUID_USER2})
    assert foo.state.pl(GUID_USER2) is None
    n = len(core.hub.confirms)
    await call(core, "foobar_raw", tool="rename_playlist", arguments={"playlist_guid": GUID_USER1, "new_name": "X"})
    assert len(core.hub.confirms) == n + 1 and foo.state.pl(GUID_USER1)["name"] == "X"


@pytest.mark.parametrize("mode, asks", [("all", True), ("non_readonly", True), ("never", False)])
async def test_the_playlist_questions_follow_the_servers_own_confirm(core, foo, mode, asks):
    """The foobar2000 entry's Confirm is the only control: all and non_readonly ask before deleting or renaming a
    playlist or clearing a user's one; never (Don't ask) runs them, and nothing is asked, even where an answer
    of no would have stopped it."""
    s = await make_service(core, foo.url, confirm=mode)
    assert s.asks_first is asks
    await call(core, "music_playlists")                                     # connects, as any music request does
    core.hub.confirm_answer = False
    foo.state.active = GUID_USER1
    res = await call(core, "foobar_raw", tool="remove_all_tracks")
    assert ("declined" in text_of(res)) is asks and (len(core.hub.confirms) == 1) is asks
    assert (len(foo.state.pl(GUID_USER1)["items"]) == 2) is asks
    core.hub.confirms.clear()
    res = await call(core, "foobar_raw", tool="delete_playlist", arguments={"playlist_guid": GUID_USER2})
    assert ("declined" in text_of(res)) is asks and (foo.state.pl(GUID_USER2) is not None) is asks
    assert (len(core.hub.confirms) == 1) is asks


async def test_raw_clearing_user_playlist_confirms_but_connor_playlist_does_not(core, svc, foo):
    core.hub.confirm_answer = False
    foo.state.active = GUID_USER1
    res = await call(core, "foobar_raw", tool="remove_all_tracks")
    assert "declined" in text_of(res) and len(foo.state.pl(GUID_USER1)["items"]) == 2
    await call(core, "music_play", query="Bohemian Rhapsody")            # Connor playlist now active
    n = len(core.hub.confirms)
    await call(core, "foobar_raw", tool="remove_all_tracks")
    assert len(core.hub.confirms) == n and own(foo)["items"] == []
    res = await call(core, "foobar_raw", tool="get_volume")              # harmless calls pass through
    assert "volume_db" in text_of(res)


# --------------------------------------------------------------------------- availability
async def test_not_running_without_autostart(core):
    s = await make_service(core, f"http://127.0.0.1:{free_port()}/sse", running=False, autostart=False)
    res = await call(core, "music_play", query="anything")
    assert res.is_error and text_of(res) == MSG_NOT_RUNNING
    assert s.status["state"] == "not_running"
    res = await call(core, "music_now_playing")                          # read-only: never launches
    assert text_of(res).startswith(MSG_NOT_RUNNING)


async def test_autostart_not_installed(core):
    launched = []
    await make_service(core, f"http://127.0.0.1:{free_port()}/sse", running=False,
                       launcher=lambda: launched.append(1) or False)
    res = await call(core, "music_play", query="anything")
    assert text_of(res) == MSG_NOT_INSTALLED and launched == [1]


async def test_running_but_ai_server_off(core):
    s = await make_service(core, f"http://127.0.0.1:{free_port()}/sse", running=True)
    res = await call(core, "music_play", query="anything")
    assert text_of(res) == MSG_SERVER_OFF and "Preferences > Tools > AI" in text_of(res)
    assert s.status["state"] == "server_off"


async def test_autostart_launches_and_waits_for_the_server(core):
    port = free_port()
    started: list[FakeFooServer] = []
    loop = asyncio.get_running_loop()

    def launcher():
        async def boot():
            await asyncio.sleep(0.3)
            started.append(await FakeFooServer().start(port))
        asyncio.run_coroutine_threadsafe(boot(), loop)
        return True

    s = await make_service(core, f"http://127.0.0.1:{port}/sse", running=False, launcher=launcher, launch_wait_s=5)
    try:
        res = await call(core, "music_play", query="Bohemian Rhapsody")
        assert text_of(res).startswith("Playing Bohemian Rhapsody by Queen."), text_of(res)
        assert s.status["state"] == "connected"
    finally:
        for host in core.hosts:
            await host.stop()
        core.hosts.clear()
        for srv in started:
            await srv.stop()


async def test_disabled(core, foo):
    """The mcp_servers module turned off (Modules tab): the music tools are neither offered nor callable."""
    import types
    from connor.tools.base import registry
    await make_service(core, foo.url)
    core.modules = types.SimpleNamespace(is_running=lambda mid: mid != "mcp_servers")
    names = {t.name for t in registry.available(core)}
    assert "music_play" not in names and "foobar_raw" not in names
    res = await call(core, "music_play", query="x")
    assert res.is_error and "turned off" in text_of(res)


def test_eager_tools_and_vocab():
    from connor.config import Settings
    from connor.tools.base import registry
    from connor.voice.vocab import MUSIC_WORDS_MAX, collect_words
    from connor.modules.mcp_servers.integrations.foobar2000.tools import TOOLS
    eager = {t.name for t in TOOLS.specs if t.eager}
    assert all(t.module == "mcp_servers" for t in TOOLS.specs)
    assert eager == {"music_play", "music_playback", "music_now_playing", "music_volume"}
    s = Settings()
    s.general.user_name = "Sam"
    music = ["Some Band", "Sam", "AB"] + [f"Artist {i}" for i in range(60)]
    words = collect_words(s, ["Steam", "foobar2000"], music)
    assert words.count("Sam") == 1 and "Some Band" in words and "AB" not in words
    assert len([w for w in words if w.startswith("Artist ")]) == MUSIC_WORDS_MAX - 1
    assert collect_words(s) == ["Sam", "Connor"]                           # post-correction gets no music words
    s.stt.custom_words_auto = False
    assert collect_words(s, ["Steam"], music) == []
