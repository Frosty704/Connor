"""What the status bar needs to say who really speaks: tts.status and tts.voice carry the engine the Connor voice
chose, the voice's own name (never its id or path), and whether the chosen engine is still loading; and a change
of who speaks (Pocket loading, a voice saved) refreshes it. Stand-in engines only: nothing is installed or spoken."""
import asyncio
import os
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(__file__))
from voicepack_helpers import write_pack  # noqa: E402

from connor import paths
from connor.config import SettingsStore
from connor.hub import Hub
from connor.voice import voicepack
from connor.voice.tts_pocket import PocketTTS


class FakeCore:
    def __init__(self, hub, settings):
        self.hub, self.settings, self.http = hub, settings, None
        self.services, self.service_errors = {}, {}


@pytest.fixture
def voices(tmp_path, monkeypatch):
    from connor import secrets
    monkeypatch.setattr(secrets, "get", lambda name: None)
    monkeypatch.setattr(paths, "CACHE", tmp_path / "cache")
    monkeypatch.setattr(paths, "DATA", tmp_path / "data")
    root = tmp_path / "voices"
    root.mkdir()
    monkeypatch.setattr(voicepack, "voices_dir", lambda: root)
    return root


async def make_service(tmp_path, **tts_kw):
    from connor.voice import service as vs
    hub = Hub()
    hub.bind_loop(asyncio.get_running_loop())
    events = []
    hub.on_event(lambda t, d: events.append((t, d)))
    st = SettingsStore(tmp_path / "settings.json")
    st.update({"general": {"sound_effects": False}, "stt": {"engine": "whisper"}, **({"tts": tts_kw} if tts_kw else {})})
    svc = vs.create(FakeCore(hub, st))
    svc.hotkeys.start = lambda bindings: None
    svc._start_whisper_load = lambda: None
    await svc.start()
    return svc, hub, events


def of(events, kind):
    return [d for t, d in events if t == kind]


def connor_voice_says(svc, **over):
    """The Connor surface's voice speaking with its own engine, as effective_tts does: the base settings are untouched."""
    eff = svc.s.tts.model_copy(update=over)
    svc.speech.settings = lambda: SimpleNamespace(tts=eff)


async def test_a_voice_name_is_the_voices_own_name_never_its_id(tmp_path, voices):
    write_pack(voices, vid="mira-p", name="Mira Pocket")
    write_pack(voices, vid="stor-g", engine="gptsovits", name="Story Teller")
    svc, _, _ = await make_service(tmp_path)
    try:
        n = svc._voice_name
        assert n("pocket", "mira-p") == "Mira Pocket" and n("gptsovits", "stor-g") == "Story Teller"
        assert n("pocket", "builtin:alba") == "Alba"
        assert n("pocket", "stor-g") == "" and n("gptsovits", "mira-p") == ""       # the other engine's voice isn't this one's
        assert n("pocket", "ghost") == "" and n("pocket", "") == "" and n("gptsovits", "") == ""
        assert n("kokoro", "af_heart") == "af_heart" and n("azure", "en-US-AndrewMultilingualNeural").startswith("en-US")
        assert n("sapi", "HKEY_LOCAL_MACHINE\\SOFTWARE\\Voices\\Tokens\\X") == "" and n(None, "x") == ""
    finally:
        await svc.stop()


async def test_the_status_names_the_voice_that_speaks_and_the_engine_the_connor_voice_wanted(tmp_path, voices):
    write_pack(voices, vid="mira-p", name="Mira Pocket")
    svc, _, _ = await make_service(tmp_path, provider="azure", pocket_voice="mira-p")
    try:
        svc.pocket.available = lambda: True
        connor_voice_says(svc, provider="pocket")
        st = svc.tts_status()
        assert st["chosen"] == "azure" and st["wanted"] == "pocket"       # the Voice tab says Azure, the Connor voice says Pocket
        assert st["speaking_with"] == "pocket" and st["speaking_voice"] == "Mira Pocket"
        assert "mira-p" not in (st["speaking_voice"], st["wanted"])        # a label never gets the id
    finally:
        await svc.stop()


async def test_a_chosen_pocket_that_cannot_speak_yet_says_loading_and_who_speaks_instead(tmp_path, voices):
    write_pack(voices, vid="mira-p", name="Mira Pocket")
    svc, _, _ = await make_service(tmp_path, provider="pocket", pocket_voice="mira-p")
    try:
        svc.pocket._starting = True                                    # the worker is loading: available() is False meanwhile
        svc.kokoro.available = lambda: True
        st = svc.tts_status()
        assert st["wanted"] == "pocket" and st["loading"] is True
        assert st["speaking_with"] == "kokoro" and st["speaking_voice"] == svc.s.tts.kokoro_voice
        svc.pocket._starting = False
        svc.pocket.available = lambda: False                           # not installed: not loading, nothing is on its way
        svc.pocket._usable = lambda: False
        st = svc.tts_status()
        assert st["wanted"] == "pocket" and st["loading"] is False and st["speaking_with"] == "kokoro"
    finally:
        svc.pocket._starting = False
        await svc.stop()


async def test_gptsovits_idle_stopped_counts_as_on_its_way_and_a_missing_install_does_not(tmp_path, voices):
    svc, _, _ = await make_service(tmp_path, provider="gptsovits")
    try:
        svc.gsv.can_start = lambda: True
        assert svc._engine_loading("gptsovits") is True
        svc.gsv.can_start = lambda: False
        assert svc._engine_loading("gptsovits") is False and svc._engine_loading("azure") is False
    finally:
        await svc.stop()


async def test_the_voice_event_carries_a_name_and_what_was_chosen(tmp_path, voices):
    write_pack(voices, vid="mira-p", name="Mira Pocket")
    svc, hub, events = await make_service(tmp_path, provider="pocket", pocket_voice="mira-p")
    try:
        svc.pocket._starting = True
        await svc._on_voice("kokoro", "af_heart")                      # Pocket is loading: Kokoro spoke the sentence
        e = of(events, "tts.voice")[-1]
        assert e == {"provider": "kokoro", "voice": "af_heart", "name": "af_heart", "wanted": "pocket", "loading": True}
        svc.pocket._starting = False
        svc.pocket.available = lambda: True
        svc.pocket._w = SimpleNamespace(alive=True)                    # loaded
        await svc._on_voice("pocket", "mira-p")
        e = of(events, "tts.voice")[-1]
        assert e["provider"] == "pocket" and e["name"] == "Mira Pocket" and e["wanted"] == "pocket" and e["loading"] is False
    finally:
        svc.pocket._w = None
        svc.pocket._starting = False
        await svc.stop()


async def test_pocket_loading_or_finishing_refreshes_who_speaks(tmp_path, voices):
    svc, hub, events = await make_service(tmp_path, provider="pocket")
    try:
        svc.kokoro.available = lambda: True
        await svc._update_ready()
        events.clear()
        svc.pocket._starting = True
        svc.pocket._changed()                                          # what _worker does when it starts loading
        await asyncio.sleep(0.05)
        sent = of(events, "tts.status")
        assert sent and sent[-1]["wanted"] == "pocket" and sent[-1]["loading"] is True
        events.clear()
        svc.pocket._starting = False
        svc.pocket._changed()
        await asyncio.sleep(0.05)
        assert of(events, "tts.status")                                # it changed again: told again
        # an owner that doesn't want to be told (no callback) is just silent
        PocketTTS()._changed()
    finally:
        svc.pocket._starting = False
        await svc.stop()


async def test_saving_a_voices_engine_or_picking_another_connor_voice_refreshes_who_speaks(tmp_path, voices):
    svc, hub, events = await make_service(tmp_path, provider="azure")
    try:
        svc.kokoro.available = lambda: True
        await svc._update_ready()
        events.clear()
        connor_voice_says(svc, provider="kokoro", kokoro_voice="bf_emma")      # the saved voice now speaks with Kokoro
        await hub.emit("personas.tts", {"id": "storyteller"})
        await asyncio.sleep(0.05)
        sent = of(events, "tts.status")
        assert sent and sent[-1]["wanted"] == "kokoro" and sent[-1]["speaking_voice"] == "bf_emma"
        events.clear()
        svc.core.settings.update({"persona": {"connor": {"profile": "storyteller"}}})   # another Connor voice picked
        connor_voice_says(svc, provider="sapi")
        await asyncio.sleep(0.2)
        assert of(events, "tts.status") and of(events, "tts.status")[-1]["wanted"] == "sapi"
    finally:
        await svc.stop()


async def test_personas_save_tells_the_voice_service_only_when_the_voices_speech_was_in_it(tmp_path):
    from connor.personas.service import PersonasService
    hub = Hub()
    hub.bind_loop(asyncio.get_running_loop())
    seen = []
    hub.on_event(lambda t, d: seen.append((t, d)))
    ps = PersonasService(FakeCore(hub, SettingsStore(tmp_path / "settings.json")))

    async def fake_save(data):
        return {"ok": True, "id": data.get("id") or "new"}

    ps.save = fake_save
    r = await hub.handlers["personas.save"]({"id": "storyteller", "tts": {"provider": "pocket"}}, None)
    assert r == {"ok": True, "id": "storyteller"} and seen == [("personas.tts", {"id": "storyteller"})]
    seen.clear()
    await hub.handlers["personas.save"]({"id": "storyteller", "name": "Story"}, None)
    assert seen == []
