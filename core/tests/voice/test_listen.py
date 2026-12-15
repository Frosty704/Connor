"""Shared "Listen to" device: settings migration, target resolution, interpreter source,
continuous stream deadlines. No real audio devices are touched."""
import asyncio
import sys
import threading
import time
import types

import numpy as np
import pytest

from connor.config import Settings, SettingsStore
from connor.hub import Hub, hub
from connor.voice import listen


# ---------------------------------------------------------------- settings
def test_effective_device():
    s = Settings()
    assert listen.effective_device(s) is None
    s.stt.listen_device = "loopback:Y"
    assert listen.effective_device(s) == "loopback:Y"


# ---------------------------------------------------------------- target resolution
@pytest.fixture
def probe(monkeypatch):
    state = {"levels": {}, "calls": 0}

    async def fake_probe(exclude=(), seconds=listen.PROBE_S):
        state["calls"] += 1
        return dict(state["levels"])
    monkeypatch.setattr(listen, "probe_loopbacks", fake_probe)
    return state


async def test_resolve_explicit_device_does_not_probe(probe):
    s = Settings()
    s.stt.listen_device = "input:Mixer Out B1"
    assert await listen.resolve_target(s) == (("input", "Mixer Out B1"), False, [])
    assert probe["calls"] == 0


async def test_resolve_automatic_picks_loudest_device(probe):
    probe["levels"] = {"Speakers": 0.0, "Mixer Input": 0.05, "CABLE Input": 0.2}
    target, auto, active = await listen.resolve_target(Settings())
    assert target == ("loopback", "CABLE Input") and auto
    assert [n for n, _ in active] == ["CABLE Input", "Mixer Input"]


async def test_resolve_automatic_nothing_playing_uses_default_output(probe):
    probe["levels"] = {"Speakers": 0.0}
    assert await listen.resolve_target(Settings()) == (("loopback", None), True, [])


async def test_listen_commands_and_aliases(monkeypatch):
    class Core:
        settings = types.SimpleNamespace(s=Settings())
    Core.settings.s.stt.listen_device = "loopback:Dev B"
    monkeypatch.setattr(hub, "core", Core, raising=False)

    async def fake_list(timeout=8.0):
        return {"devices": [{"id": "loopback:Dev B", "name": "Dev B", "kind": "loopback"}],
                "default_playback": "Dev B", "default_recording": None}
    monkeypatch.setattr(listen, "list_devices", fake_list)
    r = await hub.handlers["listen.devices"]({}, None)
    assert r["selected"] == "loopback:Dev B" and r["devices"][0]["id"] == "loopback:Dev B"
    assert hub.handlers["music.devices"] is hub.handlers["listen.devices"]
    assert hub.handlers["music.test_device"] is hub.handlers["listen.test"]

    async def fake_cap(ctx, target, seconds):
        return np.full(44100, 0.1, np.float32), 44100, target[1], False
    monkeypatch.setattr(listen, "capture_audio", fake_cap)
    r = await hub.handlers["listen.test"]({"device": "loopback:Dev B"}, None)
    assert r["ok"] and r["hearing"] and r["device"] == "Dev B"


# ---------------------------------------------------------------- interpreter source
class FakeCore:
    def __init__(self, hub_, settings):
        self.hub, self.settings, self.http = hub_, settings, None
        self.services, self.service_errors = {}, {}


@pytest.fixture
def interp_service(monkeypatch, tmp_path, probe):
    from connor import paths, secrets
    from connor.modules.live_translation import interpreter
    from connor.voice import azure_common
    monkeypatch.setattr(secrets, "get", lambda name: None)
    monkeypatch.setattr(paths, "CACHE", tmp_path / "cache")
    monkeypatch.setattr(azure_common, "have_creds", lambda: True)
    calls = []

    def fake_start(self, target, from_lang, to_lang):
        calls.append(tuple(target))
        return {"source": target[0], "from_lang": from_lang, "to_lang": to_lang, "device": target[1] or "dflt"}
    monkeypatch.setattr(interpreter.Interpreter, "start", fake_start)
    monkeypatch.setattr(interpreter.Interpreter, "stop", lambda self: None)
    return calls


async def _svc(tmp_path):
    from connor.modules.live_translation.service import TranslationService
    h = Hub()
    h.bind_loop(asyncio.get_running_loop())
    st = SettingsStore(tmp_path / "settings.json")
    st.update({"general": {"sound_effects": False}})
    svc = TranslationService(FakeCore(h, st))

    async def no_persist(sid, data):          # don't touch the real chat_log
        return True
    svc.translation._persist = no_persist
    await svc.start()
    return svc, h, st


async def test_interpreter_uses_the_shared_device_and_ignores_a_stray_source(tmp_path, interp_service, probe):
    svc, h, st = await _svc(tmp_path)
    try:
        start = h.handlers["interpreter.start"]
        st.update({"stt": {"listen_device": "input:Mixer Out B1"}})
        r = await start({"from_lang": "ja", "to_lang": "en"}, None)
        assert interp_service[-1] == ("input", "Mixer Out B1") and "source" not in r
        assert "note" not in r
        r = await start({"source": "mic", "from_lang": "ja", "to_lang": "en"}, None)     # an old client
        assert r["already"] and len(interp_service) == 1                           # same session: no-op
        await h.handlers["interpreter.stop"]({}, None)
        st.update({"stt": {"listen_device": None}})                                 # Automatic
        probe["levels"] = {"Dev A": 0.0, "Dev B": 0.1}
        r = await start({"from_lang": "ja", "to_lang": "en"}, None)
        assert interp_service[-1] == ("loopback", "Dev B") and "Dev B" in r["note"]
        assert probe["calls"] == 1
    finally:
        await svc.stop()


# ---------------------------------------------------------------- DeviceStream deadlines
class _Rec:
    def __init__(self, mode):
        self.mode = mode

    def __enter__(self):
        if self.mode == "hang_open":
            threading.Event().wait(5)
        return self

    def __exit__(self, *a):
        return False

    def record(self, numframes):
        if self.mode == "hang_read":           # loopback with nothing playing: no frames, ever
            threading.Event().wait(5)
        time.sleep(0.01)
        return np.full((numframes, 1), 0.1, np.float32)


def fake_soundcard(mode):
    dev = types.SimpleNamespace(name="Dev A", isloopback=True, recorder=lambda **kw: _Rec(mode))
    return types.SimpleNamespace(all_microphones=lambda include_loopback=True: [dev],
                                 default_speaker=lambda: types.SimpleNamespace(name="Dev A"),
                                 default_microphone=lambda: dev)


@pytest.fixture
def sc(monkeypatch):
    def use(mode):
        monkeypatch.setitem(sys.modules, "soundcard", fake_soundcard(mode))
    monkeypatch.setattr(listen, "_com_init", lambda: False)
    monkeypatch.setattr(listen, "STREAM_OPEN_TIMEOUT_S", 0.4)
    monkeypatch.setattr(listen, "STREAM_STOP_TIMEOUT_S", 0.2)
    return use


def test_stream_delivers_chunks_and_stops(sc):
    sc("ok")
    got = []
    s = listen.DeviceStream(("loopback", None), got.append)
    s.start()
    time.sleep(0.15)
    t0 = time.monotonic()
    s.stop()
    assert time.monotonic() - t0 < 0.5
    assert got and got[0].shape == (1600,) and s.device_label == "Dev A" and s.kind == "loopback"


def test_stream_open_deadline(sc):
    sc("hang_open")
    s = listen.DeviceStream(("loopback", "Dev A"), lambda x: None)
    t0 = time.monotonic()
    with pytest.raises(TimeoutError):
        s.start()
    assert time.monotonic() - t0 < 1.0


def test_stream_stop_never_hangs_on_silent_loopback(sc):
    sc("hang_read")
    s = listen.DeviceStream(("loopback", "Dev A"), lambda x: None)
    s.start()
    t0 = time.monotonic()
    s.stop()
    assert time.monotonic() - t0 < 0.6


def test_stream_unknown_device_errors(sc):
    sc("ok")
    s = listen.DeviceStream(("input", "Nope"), lambda x: None)
    with pytest.raises(RuntimeError, match="Nope"):
        s.start()
