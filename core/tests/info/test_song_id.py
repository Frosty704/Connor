"""identify_song: PCM conversion, response parsing, error mapping, silence, capture deadlines.

No real audio devices and no network: capture and HTTP are faked. All song data is made up.
"""
from __future__ import annotations

import asyncio
import base64
import io
import json
import threading
import time
import wave

import numpy as np
import pytest

from connor.modules.song_id import tools as music
from connor.voice import listen

from .conftest import call, text_of

SR = music.SAMPLE_RATE


def tone(seconds: float, sr: int = SR, amp: float = 0.3, freq: float = 440.0) -> np.ndarray:
    t = np.arange(int(seconds * sr)) / sr
    return (amp * np.sin(2 * np.pi * freq * t)).astype(np.float32)


def _patch_audio(mp, name, value):
    """Capture/probe code lives in connor.voice.listen and is re-exported by music: patch both."""
    for mod in (music, listen):
        if hasattr(mod, name):
            mp.setattr(mod, name, value)


# --------------------------------------------------------------------------- fixtures (made-up data)
APIDOJO_MATCH = {
    "matches": [{"id": "1", "offset": 12.3}],
    "timestamp": 1,
    "track": {
        "key": "123456",
        "title": "Test Song",
        "subtitle": "Test Artist",
        "url": "https://www.shazam.com/track/123456/test-song",
        "genres": {"primary": "Synthwave"},
        "images": {"coverart": "https://img.example/cover-small.jpg",
                   "coverarthq": "https://img.example/cover-hq.jpg"},
        "share": {"href": "https://www.shazam.com/track/123456", "image": "https://img.example/share.jpg"},
        "hub": {
            "options": [{"providername": "applemusic", "actions": [
                {"type": "applemusicopen", "uri": "https://music.apple.com/us/album/test/1?i=2"}]}],
            "providers": [{"type": "SPOTIFY", "actions": [
                {"type": "uri", "uri": "spotify:search:Test%20Song%20Test%20Artist"}]}],
        },
        "sections": [
            {"type": "SONG", "metadata": [
                {"title": "Album", "text": "Placeholder Album"},
                {"title": "Label", "text": "Example Records"},
                {"title": "Released", "text": "2019"}]},
            {"type": "VIDEO", "youtubeurl": {"actions": [
                {"uri": "https://www.youtube.com/watch?v=abc123"}]}},
        ],
    },
}
NO_MATCH = {"matches": [], "timestamp": 1, "tagid": "x"}
APPLE_LIKE = {"data": [{"id": "9", "type": "songs", "attributes": {
    "name": "Another Test Song", "artistName": "Example Band", "albumName": "Sample LP",
    "releaseDate": "2021-03-04", "genreNames": ["Pop"], "url": "https://music.apple.com/us/song/9",
    "artwork": {"url": "https://img.example/{w}x{h}bb.jpg"}}}]}


# --------------------------------------------------------------------------- fake HTTP (POST)
class Resp:
    def __init__(self, status, body):
        self.status = status
        self.body = body

    async def __aenter__(self):
        if isinstance(self.body, BaseException):
            raise self.body
        return self

    async def __aexit__(self, *a):
        return False

    async def text(self):
        return self.body if isinstance(self.body, str) else json.dumps(self.body)


class PostHTTP:
    """Answers POSTs from a queue of (status, body); the last entry repeats."""

    def __init__(self, *answers):
        self.answers = list(answers) or [(200, NO_MATCH)]
        self.calls: list[dict] = []

    def post(self, url, params=None, data=None, headers=None, timeout=None):
        self.calls.append({"url": url, "params": dict(params or {}), "data": data, "headers": dict(headers or {})})
        ans = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        return Resp(*ans)


@pytest.fixture
def key(monkeypatch):
    from connor import secrets
    monkeypatch.setattr(secrets, "get", lambda name, *a, **k: "test-key" if name == "shazam_api_key" else None)


@pytest.fixture
def fake_capture(monkeypatch):
    """Replace real capture. state["audio"]: queue of arrays (last repeats); state["by_target"]:
    {(kind, name): array} overrides. Records (target, seconds)."""
    state = {"audio": [tone(5)], "by_target": {}, "calls": []}

    async def cap(ctx, target, seconds):
        target = tuple(target)
        state["calls"].append((target, seconds))
        if target in state["by_target"]:
            return state["by_target"][target], SR, target[1] or "fake device", False
        a = state["audio"].pop(0) if len(state["audio"]) > 1 else state["audio"][0]
        return a, SR, target[1] or "fake device", False

    _patch_audio(monkeypatch, "capture_audio", cap)
    return state


REAL_PROBE = music.probe_loopbacks
REAL_RECORD_SC = music._record_sc
FAKE_DEVICES = {
    "devices": [
        {"id": "loopback:Dev A", "name": "Dev A", "kind": "loopback", "label": "loopback of Dev A", "default": True},
        {"id": "loopback:Dev B", "name": "Dev B", "kind": "loopback", "label": "loopback of Dev B", "default": False},
        {"id": "input:Mic X", "name": "Mic X", "kind": "input", "label": "input", "default": True},
    ],
    "default_playback": "Dev A", "default_recording": "Mic X",
}


@pytest.fixture(autouse=True)
def no_real_audio(monkeypatch):
    """No test touches real audio devices: device listing and probing are faked by default."""
    _patch_audio(monkeypatch, "_stuck", [])
    probe = {"levels": {}, "calls": []}

    async def fake_probe(exclude=(), seconds=music.PROBE_S):
        probe["calls"].append(list(exclude))
        return dict(probe["levels"])

    async def fake_list(timeout=8.0):
        return json.loads(json.dumps(FAKE_DEVICES))

    def no_sc(*a, **k):
        raise AssertionError("real soundcard capture attempted in a test")

    _patch_audio(monkeypatch, "probe_loopbacks", fake_probe)
    _patch_audio(monkeypatch, "list_devices", fake_list)
    _patch_audio(monkeypatch, "_record_sc", no_sc)
    _patch_audio(monkeypatch, "_record_mic", no_sc)
    return probe


# --------------------------------------------------------------------------- PCM
def test_to_mono_float_int16_stereo():
    x = np.zeros((1000, 2), np.int16)
    x[:, 0] = 16384
    x[:, 1] = -16384
    y = music.to_mono_float(x, SR)
    assert y.dtype == np.float32 and y.shape == (1000,)
    assert np.allclose(y, 0.0)
    y = music.to_mono_float(np.full(10, 16384, np.int16), SR)
    assert np.allclose(y, 0.5)


def test_to_mono_float_resamples_48k():
    x = tone(1.0, sr=48000)
    y = music.to_mono_float(x, 48000)
    assert abs(len(y) - SR) <= 2
    assert 0.15 < music.rms(y) < 0.25            # 0.3 amplitude sine -> rms ~0.212


def test_to_mono_float_cleans_nan():
    y = music.to_mono_float(np.array([np.nan, np.inf, -np.inf, 0.5], np.float32), SR)
    assert np.isfinite(y).all()


def test_pcm16_size_cap_and_b64_under_500kb():
    pcm = music.to_pcm16(tone(10, sr=48000), 48000)
    assert len(pcm) == music.MAX_SAMPLES * 2
    b64 = music.pcm_b64(pcm)
    assert len(b64) <= 500_000
    assert base64.b64decode(b64) == pcm


def test_pcm16_short_audio_kept_whole():
    pcm = music.to_pcm16(tone(1.0), SR)
    assert len(pcm) == SR * 2
    s = np.frombuffer(pcm, "<i2")
    assert s.max() <= 32767 and abs(int(s.max()) - int(0.3 * 32767)) < 50


def test_pcm16_picks_loudest_window():
    x = np.concatenate([np.zeros(SR * 5, np.float32), tone(5)])
    s = np.frombuffer(music.to_pcm16(x, SR), "<i2").astype(np.float32) / 32767
    assert music.rms(s) > 0.18                    # the music, not the leading silence


def test_pcm16_clips():
    s = np.frombuffer(music.to_pcm16(np.array([2.0, -2.0], np.float32), SR), "<i2")
    assert list(s) == [32767, -32767]


def test_pcm_b64_rejects_oversize():
    with pytest.raises(ValueError):
        music.pcm_b64(b"\0" * (music.MAX_RAW_BYTES + 3))


def test_wav_bytes():
    pcm = music.to_pcm16(tone(0.5), SR)
    with wave.open(io.BytesIO(music.wav_bytes(pcm))) as w:
        assert (w.getnchannels(), w.getsampwidth(), w.getframerate()) == (1, 2, SR)
        assert w.getnframes() == len(pcm) // 2


# --------------------------------------------------------------------------- parsing
def test_parse_apidojo_match():
    s = music.parse_song(APIDOJO_MATCH)
    assert s["title"] == "Test Song" and s["artist"] == "Test Artist"
    assert s["album"] == "Placeholder Album" and s["year"] == "2019" and s["genre"] == "Synthwave"
    assert s["cover_url"] == "https://img.example/cover-hq.jpg"
    assert s["shazam_url"].startswith("https://www.shazam.com/track/123456")
    assert s["apple_music_url"] == "https://music.apple.com/us/album/test/1?i=2"
    assert s["spotify_url"] == "https://open.spotify.com/search/Test%20Song%20Test%20Artist"
    assert s["youtube_url"] == "https://www.youtube.com/watch?v=abc123"
    assert not any("lyric" in k for k in s)


def test_parse_minimal_track_fills_search_links():
    s = music.parse_song({"track": {"title": "Test Song", "subtitle": "Test Artist"}})
    assert s["album"] is None and s["year"] is None and s["cover_url"] is None
    assert s["spotify_url"] == "https://open.spotify.com/search/Test%20Song%20Test%20Artist"
    assert s["youtube_url"] == "https://www.youtube.com/results?search_query=Test+Song+Test+Artist"


def test_parse_spotify_uri_forms():
    assert music._spotify_https("spotify:track:abc") == "https://open.spotify.com/track/abc"
    assert music._spotify_https("https://open.spotify.com/track/x") == "https://open.spotify.com/track/x"
    assert music._spotify_https("spotify:weird") is None


def test_parse_apple_like():
    s = music.parse_song(APPLE_LIKE)
    assert (s["title"], s["artist"], s["album"], s["year"]) == ("Another Test Song", "Example Band", "Sample LP", "2021")
    assert s["cover_url"] == "https://img.example/400x400bb.jpg"
    assert s["apple_music_url"] == "https://music.apple.com/us/song/9"


@pytest.mark.parametrize("data", [NO_MATCH, {}, {"track": {}}, {"data": []}, {"track": {"title": ""}}])
def test_parse_no_match(data):
    assert music.parse_song(data) is None


def test_decode():
    assert music._decode("") == {}
    assert music._decode('[{"a": 1}]') == {"data": [{"a": 1}]}
    with pytest.raises(music.ShazamError):
        music._decode("<html>oops</html>")


def test_describe():
    assert music.describe({"title": "Test Song", "artist": "Test Artist", "album": "A", "year": "2020"}) == \
        "That's 'Test Song' by Test Artist (A, 2020)."


def test_api_variant_and_host():
    assert music.api_variant("shazam-core.p.rapidapi.com") == "core"
    assert music.api_variant("shazam.p.rapidapi.com") == "apidojo"
    assert music._clean_host("https://shazam.p.rapidapi.com/") == "shazam.p.rapidapi.com"
    assert music._clean_host("") == "shazam.p.rapidapi.com"


# --------------------------------------------------------------------------- error mapping
@pytest.mark.parametrize("status,needle,fatal", [
    (401, "rejected the key", True),
    (403, "subscribe", True),
    (429, "quota", True),
    (413, "too large", True),
    (500, "having problems", False),
    (503, "having problems", False),
    (400, "HTTP 400", True),
])
def test_map_http_error(status, needle, fatal):
    e = music.map_http_error(status, json.dumps({"message": "detail here"}), "shazam.p.rapidapi.com")
    assert needle in str(e) and e.fatal is fatal
    if status in (401, 403, 429, 400):
        assert "detail here" in str(e)


# --------------------------------------------------------------------------- tool
async def test_no_key(core, monkeypatch, fake_capture):
    from connor import secrets
    monkeypatch.setattr(secrets, "get", lambda *a, **k: None)
    res = await call(core, "identify_song")
    assert res.is_error and "Shazam API key" in text_of(res)
    assert fake_capture["calls"] == []


async def test_bad_source(core, key, fake_capture):
    res = await call(core, "identify_song", source="radio")
    assert res.is_error and fake_capture["calls"] == []


async def test_match_system(core, key, fake_capture):
    core.http = PostHTTP((200, APIDOJO_MATCH))
    res = await call(core, "identify_song")
    assert not res.is_error, text_of(res)
    t = text_of(res)
    assert "Test Song" in t and "Test Artist" in t and "lyric" not in t.lower()
    assert core.hub.kinds() == ["song"]
    card = core.hub.cards[0][1]
    assert card["source"] == "system" and card["title"] == "Test Song" and card["year"] == "2019"
    assert not any("lyric" in k for k in card)
    assert fake_capture["calls"] == [(("loopback", None), 5.0)]
    assert card["device"] == "fake device" and "Heard on: fake device" in t
    (c,) = core.http.calls
    assert c["url"] == "https://shazam.p.rapidapi.com/songs/v2/detect"
    assert c["headers"]["X-RapidAPI-Key"] == "test-key"
    assert c["headers"]["X-RapidAPI-Host"] == "shazam.p.rapidapi.com"
    assert c["headers"]["Content-Type"] == "text/plain"
    assert c["params"]["locale"] == "en-US" and c["params"]["timezone"]
    assert len(c["data"]) <= 500_000
    raw = base64.b64decode(c["data"])
    assert len(raw) == music.MAX_SAMPLES * 2              # 5 s capture trimmed to the 4.25 s budget


async def test_mic_source_and_seconds_clamped(core, key, fake_capture):
    core.http = PostHTTP((200, APIDOJO_MATCH))
    res = await call(core, "identify_song", source="microphone", seconds=99)
    assert not res.is_error
    assert fake_capture["calls"] == [(("mic", None), music.MAX_SECONDS)]
    assert core.hub.cards[0][1]["source"] == "mic"


async def test_retry_once_on_no_match(core, key, fake_capture):
    core.http = PostHTTP((200, NO_MATCH), (200, APIDOJO_MATCH))
    res = await call(core, "identify_song")
    assert not res.is_error and "Test Song" in text_of(res)
    assert len(core.http.calls) == 2
    assert [s for _, s in fake_capture["calls"]] == [5.0, 5.0 + music.RETRY_EXTRA_S]


async def test_no_match_twice(core, key, fake_capture):
    core.http = PostHTTP((200, ""), (200, NO_MATCH))
    res = await call(core, "identify_song")
    assert not res.is_error and "Couldn't recognize it after two tries" in text_of(res)
    assert len(core.http.calls) == 2 and core.hub.cards == []


@pytest.mark.parametrize("status,needle", [(401, "rejected the key"), (403, "subscribe"), (429, "quota")])
async def test_fatal_http_errors_not_retried(core, key, fake_capture, status, needle):
    core.http = PostHTTP((status, {"message": "nope"}))
    res = await call(core, "identify_song")
    assert res.is_error and needle in text_of(res)
    assert len(core.http.calls) == 1 and len(fake_capture["calls"]) == 1


async def test_server_error_retried(core, key, fake_capture):
    core.http = PostHTTP((502, "bad gateway"), (200, APIDOJO_MATCH))
    res = await call(core, "identify_song")
    assert not res.is_error and "Test Song" in text_of(res)
    assert len(core.http.calls) == 2


async def test_network_error_twice(core, key, fake_capture):
    import aiohttp
    core.http = PostHTTP((0, aiohttp.ClientConnectionError("down")))
    res = await call(core, "identify_song")
    assert res.is_error and "Network error" in text_of(res)


async def test_endpoint_fallback_on_404(core, key, fake_capture):
    core.http = PostHTTP((404, ""), (200, APIDOJO_MATCH))
    res = await call(core, "identify_song")
    assert not res.is_error
    assert [c["url"].rsplit("/", 2)[-2] for c in core.http.calls] == ["v2", "v3"]


async def test_shazam_core_multipart(core, key, fake_capture):
    core.settings.s.modules.section("song_id").shazam_host = "shazam-core.p.rapidapi.com"
    core.http = PostHTTP((200, APIDOJO_MATCH))
    res = await call(core, "identify_song")
    assert not res.is_error
    (c,) = core.http.calls
    assert c["url"] == "https://shazam-core.p.rapidapi.com/v1/tracks/recognize"
    import aiohttp
    assert isinstance(c["data"], aiohttp.FormData)


async def test_silence_skips_request(core, key, fake_capture, no_real_audio):
    fake_capture["audio"] = [np.zeros(SR * 5, np.float32)]
    core.http = PostHTTP()
    res = await call(core, "identify_song")
    t = text_of(res)
    assert not res.is_error and "silence" in t and "Nothing seems to be playing on any playback device" in t
    assert core.http.calls == []
    assert no_real_audio["calls"] == [["fake device"]]       # looked for another device with audio


async def test_mic_silence_does_not_probe(core, key, fake_capture, no_real_audio):
    fake_capture["audio"] = [np.zeros(SR * 5, np.float32)]
    res = await call(core, "identify_song", source="mic")
    assert "only picked up silence" in text_of(res) and no_real_audio["calls"] == []


async def test_no_frames_counts_as_silence_mic(core, key, fake_capture):
    fake_capture["audio"] = [np.zeros(0, np.float32)]
    core.http = PostHTTP()
    res = await call(core, "identify_song", source="mic")
    assert "no audio" in text_of(res) and core.http.calls == []


async def test_capture_error_reported(core, key, monkeypatch):
    async def boom(ctx, source, seconds):
        raise RuntimeError("device gone")
    _patch_audio(monkeypatch, "capture_audio", boom)
    res = await call(core, "identify_song")
    assert res.is_error and "device gone" in text_of(res)


# --------------------------------------------------------------------------- capture deadline
@pytest.fixture
def release():
    ev = threading.Event()
    yield ev
    ev.set()                                   # let the blocked fake worker threads exit


async def test_run_capture_deadline_with_hung_worker(release):
    def hung(job):
        release.wait()                         # like a WASAPI loopback read with nothing playing

    t0 = time.monotonic()
    audio, sr, dev, timed_out = await asyncio.wait_for(music.run_capture(hung, 0.2, grace=0.2), 5)
    assert time.monotonic() - t0 < 2.0
    assert timed_out and len(audio) == 0 and sr == SR
    assert len(music._stuck) == 1


async def test_run_capture_keeps_partial_audio(release):
    def partial(job):
        job.add(tone(0.5))
        release.wait()

    audio, _, _, timed_out = await asyncio.wait_for(music.run_capture(partial, 0.2, grace=0.2), 5)
    assert timed_out and len(audio) == SR // 2


async def test_run_capture_refuses_when_stuck(release):
    def hung(job):
        release.wait()
    for _ in range(music.MAX_STUCK):
        await music.run_capture(hung, 0.05, grace=0.05)
    with pytest.raises(RuntimeError, match="stuck"):
        await music.run_capture(hung, 0.05, grace=0.05)


async def test_run_capture_normal_and_error():
    def ok(job):
        job.add(np.stack([tone(0.3), tone(0.3)], axis=1))     # stereo chunk -> mono
    audio, _, _, timed_out = await music.run_capture(ok, 1.0, grace=1.0)
    assert not timed_out and len(audio) == int(0.3 * SR)

    def bad(job):
        raise OSError("no device")
    with pytest.raises(OSError):
        await music.run_capture(bad, 1.0, grace=1.0)


async def test_tool_returns_within_deadline_when_capture_hangs(core, key, monkeypatch, release):
    def hung(job, kind, name):
        release.wait()
    _patch_audio(monkeypatch, "_record_sc", hung)
    monkeypatch.setattr(music, "MIN_SECONDS", 0.2)
    _patch_audio(monkeypatch, "CAPTURE_GRACE_S", 0.3)
    core.http = PostHTTP()
    t0 = time.monotonic()
    res = await asyncio.wait_for(call(core, "identify_song", seconds=0.2), 5)
    assert time.monotonic() - t0 < 2.5
    assert "silence" in text_of(res) and core.http.calls == []


# --------------------------------------------------------------------------- device choice
@pytest.mark.parametrize("spec,want", [
    (None, ("loopback", None)), ("", ("loopback", None)),
    ("loopback:Mixer Input (Virtual Audio Mixer)", ("loopback", "Mixer Input (Virtual Audio Mixer)")),
    ("input:Mixer Out B1 (Virtual Audio Mixer)", ("input", "Mixer Out B1 (Virtual Audio Mixer)")),
    ("Input: Mic X ", ("input", "Mic X")), ("loopback:", ("loopback", None)), ("CABLE Output", ("any", "CABLE Output")),
])
def test_parse_device(spec, want):
    assert music.parse_device(spec) == want


@pytest.mark.parametrize("device,source,want,auto", [
    (None, None, ("loopback", None), True),                              # Automatic: the PC's audio (no default_source setting)
    (None, "system", ("loopback", None), True),
    ("input:Out B1", None, ("input", "Out B1"), False),                  # the chosen device wins
    ("input:Out B1", "system", ("input", "Out B1"), False),
    ("loopback:Dev B", "mic", ("mic", None), False),                     # explicit "mic" = the room mic
    (None, "mic", ("mic", None), False),
])
def test_choose_target(core, device, source, want, auto):
    t = core.settings.s.modules.section("song_id")
    assert music.choose_target(t, source, device) == (want, auto)


def test_song_id_has_one_setting_and_listens_five_seconds():
    """Listen time and the Automatic source were settings nobody changed: fixed (tools.LISTEN_S, PC audio)."""
    from connor.modules.song_id.settings import SongIdSettings
    assert list(SongIdSettings.model_fields) == ["shazam_host"] and music.LISTEN_S == 5.0


async def test_auto_switches_to_device_with_audio(core, key, fake_capture, no_real_audio):
    fake_capture["audio"] = [np.zeros(SR * 5, np.float32)]                  # default output: silent
    fake_capture["by_target"][("loopback", "Dev B")] = tone(5)
    no_real_audio["levels"] = {"Dev C": 0.0, "Dev B": 0.2, "Dev D": 0.01}
    core.http = PostHTTP((200, APIDOJO_MATCH))
    res = await call(core, "identify_song")
    t = text_of(res)
    assert not res.is_error and "Test Song" in t
    assert "Heard on: Dev B" in t and "default output (fake device) was silent" in t
    assert core.hub.cards[0][1]["device"] == "Dev B"
    assert [c[0] for c in fake_capture["calls"]] == [("loopback", None), ("loopback", "Dev B")]
    assert len(core.http.calls) == 1


async def test_auto_retry_keeps_switched_device(core, key, fake_capture, no_real_audio):
    fake_capture["audio"] = [np.zeros(SR * 5, np.float32)]
    fake_capture["by_target"][("loopback", "Dev B")] = tone(5)
    no_real_audio["levels"] = {"Dev B": 0.2}
    core.http = PostHTTP((200, NO_MATCH), (200, APIDOJO_MATCH))
    res = await call(core, "identify_song")
    assert not res.is_error and "Test Song" in text_of(res)
    assert [c[0] for c in fake_capture["calls"]] == [("loopback", None), ("loopback", "Dev B"), ("loopback", "Dev B")]
    assert len(no_real_audio["calls"]) == 1                                 # probed once only


async def test_explicit_device_used(core, key, fake_capture, no_real_audio):
    core.settings.s.stt.listen_device = "input:Mixer Out B1"
    core.http = PostHTTP((200, APIDOJO_MATCH))
    res = await call(core, "identify_song")
    assert not res.is_error
    assert fake_capture["calls"][0][0] == ("input", "Mixer Out B1")
    assert core.hub.cards[0][1]["device"] == "Mixer Out B1" and core.hub.cards[0][1]["source"] == "system"


async def test_explicit_silent_device_points_to_active_one(core, key, fake_capture, no_real_audio):
    core.settings.s.stt.listen_device = "loopback:Dev A"
    fake_capture["audio"] = [np.zeros(SR * 5, np.float32)]
    fake_capture["by_target"][("loopback", "Dev B")] = tone(5)
    no_real_audio["levels"] = {"Dev B": 0.2}
    core.http = PostHTTP()
    res = await call(core, "identify_song")
    t = text_of(res)
    assert "silence from 'Dev A'" in t and "Audio is currently playing on 'Dev B'" in t
    assert [c[0] for c in fake_capture["calls"]] == [("loopback", "Dev A")]  # no silent switch
    assert core.http.calls == []


async def test_device_not_found_error(core, key, monkeypatch):
    async def missing(ctx, target, seconds):
        raise LookupError("no recording device named 'Gone'")
    _patch_audio(monkeypatch, "capture_audio", missing)
    core.settings.s.stt.listen_device = "input:Gone"
    res = await call(core, "identify_song")
    assert res.is_error and "Gone" in text_of(res) and "Listen to" in text_of(res)


# --------------------------------------------------------------------------- probe (fake workers)
async def test_probe_parallel_with_deadline(monkeypatch, release):
    def worker(job, kind, name):
        assert kind == "loopback"
        if name == "Dev A":
            job.add(tone(job.seconds))
        elif name == "Dev B":
            job.add(np.zeros(int(job.seconds * SR), np.float32))
        else:
            release.wait()                                   # a device that never delivers frames
    devs = {"devices": FAKE_DEVICES["devices"] + [
        {"id": "loopback:Dev Hang", "name": "Dev Hang", "kind": "loopback", "label": "", "default": False}]}

    async def fake_list(timeout=8.0):
        return devs
    _patch_audio(monkeypatch, "list_devices", fake_list)
    _patch_audio(monkeypatch, "_record_sc", worker)
    _patch_audio(monkeypatch, "PROBE_GRACE_S", 0.3)
    t0 = time.monotonic()
    levels = await asyncio.wait_for(REAL_PROBE(seconds=0.3), 5)
    assert time.monotonic() - t0 < 2.0
    assert levels["Dev A"] > 0.15 and levels["Dev B"] == 0.0 and levels["Dev Hang"] == 0.0
    assert "Mic X" not in levels                                       # inputs are not probed
    assert music._stuck == []                                          # probes don't count as stuck
    assert music.active_devices(levels) == [("Dev A", levels["Dev A"])]
    levels = await asyncio.wait_for(REAL_PROBE(exclude=["Dev A", "Dev Hang"], seconds=0.2), 5)
    assert set(levels) == {"Dev B"}


async def test_probe_listing_failure(monkeypatch):
    async def bad_list(timeout=8.0):
        raise asyncio.TimeoutError()
    _patch_audio(monkeypatch, "list_devices", bad_list)
    assert await REAL_PROBE() == {}


async def test_in_thread_timeout(release):
    t0 = time.monotonic()
    with pytest.raises(asyncio.TimeoutError):
        await music._in_thread(release.wait, 0.2)
    assert time.monotonic() - t0 < 1.5
    assert await music._in_thread(lambda a, b: a + b, 2, 2, 3) == 5


def test_dbfs():
    assert music.dbfs(0) is None and music.dbfs(1.0) == 0.0 and music.dbfs(0.1) == -20.0


# --------------------------------------------------------------------------- soundcard glue (fake module)
class FakeRecorder:
    def __init__(self, m):
        self.m = m

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def record(self, numframes):
        return np.full((numframes, 1), 0.25, np.float32)


class FakeSCDev:
    def __init__(self, name, isloopback):
        self.name, self.isloopback = name, isloopback

    def recorder(self, samplerate, channels=None, blocksize=None):
        return FakeRecorder(self)


class FakeSC:
    def __init__(self):
        self.mics = [FakeSCDev("Mixer Input (Virtual Audio Mixer)", True),
                     FakeSCDev("Speakers (Realtek HD)", True),
                     FakeSCDev("Mixer Out B1 (Virtual Audio Mixer)", False),
                     FakeSCDev("Microphone (USB)", False)]

    def all_microphones(self, include_loopback=False):
        return [m for m in self.mics if include_loopback or not m.isloopback]

    def default_speaker(self):
        return FakeSCDev("Mixer Input (Virtual Audio Mixer)", False)

    def default_microphone(self):
        return self.mics[3]


@pytest.fixture
def fake_sc(monkeypatch):
    import sys
    sc = FakeSC()
    monkeypatch.setitem(sys.modules, "soundcard", sc)
    _patch_audio(monkeypatch, "_com_init", lambda: False)
    return sc


def test_sc_find(fake_sc):
    f = lambda k, n: music._sc_find(fake_sc, k, n).name     # noqa: E731
    assert f("loopback", None) == "Mixer Input (Virtual Audio Mixer)"
    assert f("input", None) == "Microphone (USB)"
    assert f("loopback", "speakers (realtek hd)") == "Speakers (Realtek HD)"
    assert f("input", "out b1") == "Mixer Out B1 (Virtual Audio Mixer)"
    assert music._sc_find(fake_sc, "any", "Mixer").isloopback                  # playback first
    with pytest.raises(LookupError, match="recording device"):
        f("input", "Speakers (Realtek HD)")


def test_list_devices_sync(fake_sc):
    r = music.list_devices_sync()
    assert r["default_playback"] == "Mixer Input (Virtual Audio Mixer)"
    assert r["default_recording"] == "Microphone (USB)"
    ids = [d["id"] for d in r["devices"]]
    assert ids[0] == "loopback:Mixer Input (Virtual Audio Mixer)"      # default playback first
    assert ids.index("input:Microphone (USB)") < ids.index("input:Mixer Out B1 (Virtual Audio Mixer)")
    d = r["devices"][0]
    assert d["kind"] == "loopback" and d["default"] and d["label"].startswith("loopback of ")


async def test_record_sc_with_fake_module(fake_sc, monkeypatch):
    _patch_audio(monkeypatch, "_record_sc", REAL_RECORD_SC)     # real worker, fake soundcard module
    audio, sr, dev, timed_out = await music.capture_audio(None, ("input", "Out B1"), 0.3)
    assert not timed_out and dev == "Mixer Out B1 (Virtual Audio Mixer)"
    assert len(audio) >= int(0.3 * SR) and abs(music.rms(audio) - 0.25) < 1e-3


# --------------------------------------------------------------------------- hub commands
async def test_cmd_music_devices(core, monkeypatch):
    from connor.hub import hub
    monkeypatch.setattr(hub, "core", core)
    core.settings.s.stt.listen_device = "loopback:Dev B"
    r = await hub.handlers["music.devices"]({}, None)
    assert [d["id"] for d in r["devices"]] == ["loopback:Dev A", "loopback:Dev B", "input:Mic X"]
    assert r["selected"] == "loopback:Dev B" and r["default_playback"] == "Dev A"


async def test_cmd_music_devices_timeout(monkeypatch):
    from connor.hub import hub

    async def slow(timeout=8.0):
        raise asyncio.TimeoutError()
    _patch_audio(monkeypatch, "list_devices", slow)
    r = await hub.handlers["music.devices"]({}, None)
    assert r["devices"] == [] and "timed out" in r["error"]


async def test_cmd_test_device(fake_capture, no_real_audio):
    from connor.hub import hub
    fake_capture["by_target"][("loopback", "Dev B")] = tone(2)
    r = await hub.handlers["music.test_device"]({"device": "loopback:Dev B"}, None)
    assert r["ok"] and r["hearing"] and r["status"] == "audio" and r["device"] == "Dev B"
    assert -20 < r["dbfs"] < -10 and "active" not in r
    assert fake_capture["calls"][-1] == (("loopback", "Dev B"), music.TEST_S)

    fake_capture["audio"] = [np.zeros(SR * 2, np.float32)]
    no_real_audio["levels"] = {"Dev B": 0.2, "Dev C": 0.0}
    r = await hub.handlers["music.test_device"]({"device": ""}, None)
    assert r["ok"] and not r["hearing"] and r["status"] == "silent" and r["dbfs"] is None
    assert r["active"] == [{"id": "loopback:Dev B", "name": "Dev B", "dbfs": music.dbfs(0.2)}]
    assert fake_capture["calls"][-1][0] == ("loopback", None)


async def test_cmd_test_device_error(monkeypatch):
    from connor.hub import hub

    async def boom(ctx, target, seconds):
        raise LookupError("no playback device named 'X'")
    _patch_audio(monkeypatch, "capture_audio", boom)
    r = await hub.handlers["music.test_device"]({"device": "loopback:X", "seconds": 99}, None)
    assert not r["ok"] and "X" in r["error"]
