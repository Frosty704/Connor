"""The character voices in the speech policy and the voice service: the fallback rows, the voice checks in
available(), _voice_for, the config keys, and the voicepacks.* hub commands. Stand-in engines only: no engine
is installed, started or spoken through."""
import asyncio
import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(__file__))
from voicepack_helpers import edit_manifest, write_pack  # noqa: E402

from connor import paths
from connor.config import Settings, SettingsStore
from connor.hub import Hub
from connor.voice import voicepack
from connor.voice.player import Player
from connor.voice.speech import FALLBACKS, NAMES, SpeechEngine, choose_provider, first_available
from connor.voice.tts_base import TTSError, TTSOptions, TTSProvider

ALL = ("azure", "elevenlabs", "kokoro", "sapi", "pocket", "gptsovits")


def av(**kw):
    return {n: kw.get(n, False) for n in ALL}


def tts(**kw):
    s = Settings()
    for k, v in kw.items():
        setattr(s.tts, k, v)
    return s


@pytest.fixture
def voices(tmp_path, monkeypatch):
    root = tmp_path / "voices"
    root.mkdir()
    monkeypatch.setattr(voicepack, "voices_dir", lambda: root)
    src = tmp_path / "from"
    src.mkdir()
    return root, src


# ------------------------------------------------------------------ the fallback table
def test_the_new_rows_are_the_designed_ones():
    assert FALLBACKS["gptsovits"] == ("pocket", "kokoro", "sapi")
    assert FALLBACKS["pocket"] == ("kokoro", "sapi")
    assert FALLBACKS["azure"] == ("kokoro", "sapi") and FALLBACKS["elevenlabs"] == ("azure", "kokoro", "sapi")
    assert FALLBACKS["kokoro"] == ("sapi",) and FALLBACKS["sapi"] == ("kokoro",)
    assert NAMES["pocket"] == "Pocket" and NAMES["gptsovits"] == "GPT-SoVITS"


def reachable(start: str) -> set[str]:
    seen, todo = set(), [start]
    while todo:
        for nxt in FALLBACKS.get(todo.pop(), ()):
            if nxt not in seen:
                seen.add(nxt)
                todo.append(nxt)
    return seen


def test_no_path_from_a_free_voice_to_a_paid_one_and_none_from_a_cloud_voice_to_a_character():
    for free in ("pocket", "gptsovits", "kokoro", "sapi"):
        assert not reachable(free) & {"azure", "elevenlabs"}, free
    for cloud in ("azure", "elevenlabs"):
        assert not reachable(cloud) & {"pocket", "gptsovits"}, cloud
    assert "gptsovits" not in reachable("pocket") and "pocket" in reachable("gptsovits")
    for chosen in ("pocket", "gptsovits"):
        assert chosen not in reachable(chosen)                           # no loops through the new rows


def test_choosing_a_character_voice_that_cannot_speak_goes_down_the_free_order():
    s = tts(provider="gptsovits")
    assert choose_provider(s.tts, av(gptsovits=True, pocket=True)) == ("gptsovits", "")
    assert choose_provider(s.tts, av(pocket=True, kokoro=True, sapi=True)) == ("pocket", "gptsovits unavailable")
    assert choose_provider(s.tts, av(kokoro=True, sapi=True))[0] == "kokoro"
    assert choose_provider(s.tts, av(sapi=True))[0] == "sapi"
    assert choose_provider(s.tts, av(azure=True, elevenlabs=True))[0] is None            # never a paid one
    s = tts(provider="pocket")
    assert choose_provider(s.tts, av(pocket=True, gptsovits=True)) == ("pocket", "")
    assert choose_provider(s.tts, av(gptsovits=True, azure=True, kokoro=True))[0] == "kokoro"    # not up to GPT-SoVITS


def test_a_cloud_choice_never_becomes_a_character_voice():
    for chosen in ("azure", "elevenlabs"):
        s = tts(provider=chosen)
        assert choose_provider(s.tts, av(pocket=True, gptsovits=True))[0] is None
        assert first_available(chosen, av(pocket=True, gptsovits=True, sapi=True)) == "sapi"


# ------------------------------------------------------------------ the engine, with fakes
class Fake(TTSProvider):
    def __init__(self, name, ok=True, fail=None):
        self.name, self.ok, self.fail = name, ok, fail
        self.sample_rate = 24000
        self.calls: list[tuple[str, str, str]] = []

    def available(self):
        return self.ok

    @property
    def unavailable_reason(self):
        return "" if self.ok else f"{self.name} not ready"

    async def synthesize_stream(self, text, voice, opts):
        self.calls.append((text, voice, opts.rate))
        if self.fail:
            raise self.fail
        yield b"\x10\x00" * 240

    async def list_voices(self, refresh=False):
        return []


class Backend:
    samplerate = 24000

    def start(self, fill):
        pass

    def close(self):
        pass


def build(settings, **fakes):
    notes, voices_said = [], []
    provs = {n: fakes.get(n) or Fake(n, ok=False) for n in ALL}

    async def notify(t, x, lvl):
        notes.append((t, x, lvl))

    async def on_voice(p, v):
        voices_said.append((p, v))

    eng = SpeechEngine(provs, Player(Backend), lambda: settings, notify=notify, on_voice=on_voice)
    eng.start()
    return eng, provs, notes, voices_said


async def speak(eng, *sentences):
    r = eng.open_reply("t")
    for s in sentences:
        r.feed(s + " ")
    await r.close()
    end = asyncio.get_running_loop().time() + 3
    while eng._busy or not eng._queue.empty():
        assert asyncio.get_running_loop().time() < end, "never idle"
        await asyncio.sleep(0.005)


async def test_available_asks_for_the_chosen_voice_not_just_the_engine(voices):
    root, src = voices
    write_pack(root, vid="mira-p")
    write_pack(root, vid="mira-v2", engine="gptsovits")
    bad = write_pack(root, vid="broken")
    (bad / "voice.safetensors").unlink()
    eng, p, _, _ = build(tts(), pocket=Fake("pocket"), gptsovits=Fake("gptsovits"))

    def avail(**kw):
        eng.settings = lambda: tts(**kw)
        return eng.available()

    a = avail()                                                     # nothing chosen: Pocket has its built-in, GPT-SoVITS none
    assert a["pocket"] is True and a["gptsovits"] is False
    a = avail(pocket_voice="mira-p", gptsovits_voice="mira-v2")
    assert a["pocket"] is True and a["gptsovits"] is True
    a = avail(pocket_voice="ghost", gptsovits_voice="ghost")
    assert a["pocket"] is False and a["gptsovits"] is False
    a = avail(pocket_voice="broken")
    assert a["pocket"] is False
    a = avail(pocket_voice="mira-v2", gptsovits_voice="mira-p")      # each engine only speaks its own kind
    assert a["pocket"] is False and a["gptsovits"] is False
    a = avail(pocket_voice="builtin:alba")
    assert a["pocket"] is True
    await eng.stop()


async def test_an_engine_that_is_not_installed_stays_unavailable_whatever_the_voice(voices):
    root, _ = voices
    write_pack(root, vid="mira-p")
    eng, _, _, _ = build(tts(pocket_voice="mira-p"), pocket=Fake("pocket", ok=False))
    assert eng.available()["pocket"] is False
    await eng.stop()


def test_voice_for_names_each_engines_voice_and_applies_no_rate():
    s = tts(rate="+30%", pocket_voice="mira-p", gptsovits_voice="mira-v2", kokoro_voice="am_adam").tts
    assert SpeechEngine._voice_for("pocket", s)[0] == "mira-p"
    assert SpeechEngine._voice_for("gptsovits", s)[0] == "mira-v2"
    for prov in ("pocket", "gptsovits"):
        assert SpeechEngine._voice_for(prov, s)[1] == TTSOptions()          # Pocket and GPT-SoVITS take no rate
    assert SpeechEngine._voice_for("kokoro", s) == ("am_adam", TTSOptions(rate="+30%"))
    assert SpeechEngine._voice_for("pocket", tts().tts)[0] == "builtin:alba"
    assert SpeechEngine._voice_for("gptsovits", tts().tts)[0] == ""


async def test_gptsovits_failing_hands_the_reply_to_the_pocket_voice_then_kokoro_and_never_to_a_paid_one(voices):
    root, _ = voices
    write_pack(root, vid="mira-p")
    write_pack(root, vid="mira-v2", engine="gptsovits")
    s = tts(provider="gptsovits", gptsovits_voice="mira-v2", pocket_voice="mira-p")
    eng, p, notes, said = build(s, gptsovits=Fake("gptsovits", fail=TTSError("server starting", "other")),
                                pocket=Fake("pocket"), azure=Fake("azure"), elevenlabs=Fake("elevenlabs"),
                                kokoro=Fake("kokoro"))
    await speak(eng, "One.", "Two.")
    assert [c[:2] for c in p["gptsovits"].calls] == [("One.", "mira-v2")]
    assert [c[:2] for c in p["pocket"].calls] == [("One.", "mira-p"), ("Two.", "mira-p")]
    assert p["azure"].calls == [] and p["elevenlabs"].calls == [] and p["kokoro"].calls == []
    assert [t for t, _, _ in notes] == ["GPT-SoVITS unavailable - using Pocket voice"]
    assert said == [("pocket", "mira-p")]
    await eng.stop()


async def test_pocket_failing_goes_to_kokoro_and_a_cloud_voice_never_goes_to_pocket(voices):
    root, _ = voices
    eng, p, notes, _ = build(tts(provider="pocket"), pocket=Fake("pocket", fail=TTSError("stalled", "other")),
                             kokoro=Fake("kokoro"), azure=Fake("azure"))
    await speak(eng, "Hi.")
    assert [c[:2] for c in p["pocket"].calls] == [("Hi.", "builtin:alba")] and [c[0] for c in p["kokoro"].calls] == ["Hi."]
    assert p["azure"].calls == []
    await eng.stop()
    eng, p, notes, _ = build(tts(), azure=Fake("azure", fail=TTSError("down", "network")), pocket=Fake("pocket"),
                             gptsovits=Fake("gptsovits"), sapi=Fake("sapi"))
    await speak(eng, "Hi.")
    assert p["pocket"].calls == [] and p["gptsovits"].calls == [] and [c[0] for c in p["sapi"].calls] == ["Hi."]
    await eng.stop()


async def test_a_chosen_character_voice_that_is_gone_is_skipped_before_it_is_tried(voices):
    root, _ = voices
    s = tts(provider="gptsovits", gptsovits_voice="removed-voice")
    eng, p, notes, _ = build(s, gptsovits=Fake("gptsovits"), pocket=Fake("pocket"), kokoro=Fake("kokoro"))
    await speak(eng, "Hi.")
    assert p["gptsovits"].calls == [] and [c[0] for c in p["pocket"].calls] == ["Hi."]
    await eng.stop()


# ------------------------------------------------------------------ the config keys
def test_the_new_keys_and_their_defaults():
    t = Settings().tts
    assert (t.pocket_voice, t.gptsovits_voice, t.gptsovits_dir) == ("", "", "")
    assert t.gptsovits_in_vr is True                                    # GPT-SoVITS speaks in VR unless the owner turns it off
    assert t.provider == "azure" and t.kokoro_voice == "af_heart"       # nothing else moved
    for prov in ("pocket", "gptsovits"):
        assert tts(provider=prov).tts.provider == prov


def test_in_vr_is_a_plain_setting_not_an_advanced_one():
    props = Settings.model_json_schema()["$defs"]["TTS"]["properties"]
    for key in ("gptsovits_in_vr", "pocket_voice", "gptsovits_voice", "gptsovits_dir"):
        assert key in props and not props[key].get("advanced"), key


def test_saved_settings_gain_the_new_defaults_and_keep_the_choice(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"tts": {"provider": "kokoro", "kokoro_voice": "bf_emma"}}), encoding="utf-8")
    t = SettingsStore(path).s.tts
    assert (t.provider, t.kokoro_voice, t.gptsovits_in_vr, t.pocket_voice) == ("kokoro", "bf_emma", True, "")
    path.write_text(json.dumps({"tts": {"provider": "gptsovits", "gptsovits_voice": "mira-v2", "gptsovits_in_vr": False,
                                        "gptsovits_dir": "D:/shared/gsv", "pocket_voice": "mira-p"}}), encoding="utf-8")
    t = SettingsStore(path).s.tts
    assert (t.provider, t.gptsovits_voice, t.gptsovits_in_vr, t.gptsovits_dir, t.pocket_voice) == \
        ("gptsovits", "mira-v2", False, "D:/shared/gsv", "mira-p")


# ------------------------------------------------------------------ the suite never reaches the owner's voices or engines
def test_tests_read_an_empty_voices_folder_of_their_own_not_the_owners():
    assert voicepack.voices_dir() != paths.ROOT / "data" / "voices"
    assert voicepack.scan() == [] and voicepack.get("anything") is None


def test_the_engines_are_not_installed_in_tests_unless_a_test_passes_its_own_folder(tmp_path):
    import importlib
    for modname in ("pocket_install", "gptsovits_install"):
        try:
            mod = importlib.import_module(f"connor.voice.{modname}")
        except ModuleNotFoundError:
            continue                                                    # that engine's chunk isn't here yet
        mod.installed.real = lambda *a, **k: "the real check ran"       # what a real install on this PC would answer
        assert mod.installed() is False                                 # asked with nothing: never the owner's own install
        assert mod.installed(tmp_path) == "the real check ran"          # asked about a folder of the test's own
        assert mod.installed(tools=tmp_path) == "the real check ran"
        assert mod.installed(None, None) is False


# ------------------------------------------------------------------ the service: voicepacks.* and who speaks
class FakeCore:
    def __init__(self, hub, settings):
        self.hub, self.settings, self.http = hub, settings, None
        self.services, self.service_errors = {}, {}


@pytest.fixture
def no_keys(monkeypatch, tmp_path):
    from connor import secrets
    monkeypatch.setattr(secrets, "get", lambda name: None)
    monkeypatch.setattr(paths, "CACHE", tmp_path / "cache")
    monkeypatch.setattr(paths, "DATA", tmp_path / "data")           # the owner's voice profiles are never read or written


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


async def test_the_commands_exist_and_list_builtin_and_imported_voices(tmp_path, no_keys, voices):
    root, src = voices
    write_pack(root, vid="mira-p")
    gone = write_pack(root, vid="no-file", engine="gptsovits")
    (gone / "ref.wav").unlink()
    svc, hub, events = await make_service(tmp_path, pocket_voice="mira-p")
    try:
        for cmd in ("voicepacks.list", "voicepacks.inspect", "voicepacks.import", "voicepacks.remove"):
            assert cmd in hub.handlers, cmd
        r = hub.handlers["voicepacks.list"]({}, None)
        assert r["builtin"] == [{"id": "builtin:alba", "name": "Alba (built in)", "engine": "pocket", "problem": ""}]
        rows = {v["id"]: v for v in r["voices"]}
        assert set(rows) == {"mira-p", "no-file"}
        assert rows["mira-p"]["problem"] == "" and rows["mira-p"]["used_by"] == ["the Voice tab"]
        assert "ref.wav" in rows["no-file"]["problem"] and rows["no-file"]["engine"] == "gptsovits"
        assert all("path" not in v for v in r["voices"])
    finally:
        await svc.stop()


async def test_list_says_which_voices_use_a_voice(tmp_path, no_keys, voices):
    from connor.personas import store
    root, _ = voices
    write_pack(root, vid="mira-p")
    svc, hub, events = await make_service(tmp_path)
    try:
        pid = store.create("Harbor Cook", "character")["id"]
        meta = store.load_meta(pid)
        meta["tts"].update(provider="pocket", pocket_voice="mira-p")
        store.save_meta(pid, meta)
        row = hub.handlers["voicepacks.list"]({}, None)["voices"][0]
        assert row["used_by"] == ["the voice Harbor Cook"]
    finally:
        await svc.stop()


async def test_import_over_the_hub_then_exists_then_replace_then_remove(tmp_path, no_keys, voices):
    root, src = voices
    d = write_pack(src)
    svc, hub, events = await make_service(tmp_path)
    try:
        info = await hub.handlers["voicepacks.inspect"]({"path": str(d)}, None)
        assert info["ok"] and (info["id"], info["engine"], info["exists"]) == ("example-voice", "pocket", False)
        r = await hub.handlers["voicepacks.import"]({"path": str(d)}, None)
        assert r["ok"] and r["voice"]["id"] == "example-voice" and "path" not in r["voice"]
        changed = of(events, "voicepacks.changed")
        assert changed and [v["id"] for v in changed[-1]["voices"]] == ["example-voice"]
        again = await hub.handlers["voicepacks.import"]({"path": str(d)}, None)
        assert again["ok"] is False and again["exists"] is True and again["name"] == "Example voice"
        edit_manifest(d, lambda m: m.update(name="Renamed"))
        r = await hub.handlers["voicepacks.import"]({"path": str(d), "replace": True}, None)
        assert r["ok"] and r["voice"]["name"] == "Renamed"
        gone = await hub.handlers["voicepacks.remove"]({"id": "example-voice"}, None)
        assert gone == {"ok": True, "removed": True} and voicepack.scan() == []
        assert of(events, "voicepacks.changed")[-1]["voices"] == []
        assert (await hub.handlers["voicepacks.remove"]({"id": "example-voice"}, None))["removed"] is False
        assert (await hub.handlers["voicepacks.remove"]({"id": "../x"}, None))["ok"] is False
    finally:
        await svc.stop()


async def test_a_refused_import_answers_with_a_plain_sentence_and_changes_nothing(tmp_path, no_keys, voices):
    root, src = voices
    d = write_pack(src)
    edit_manifest(d, lambda m: m.update(format_version=9))
    svc, hub, events = await make_service(tmp_path)
    try:
        r = await hub.handlers["voicepacks.import"]({"path": str(d)}, None)
        assert r == {"ok": False, "error": "This voice was made by a newer trainer. Update Connor."}
        assert (await hub.handlers["voicepacks.inspect"]({"path": str(src / "nothing")}, None))["ok"] is False
        assert (await hub.handlers["voicepacks.import"]({"path": ""}, None))["ok"] is False
        assert of(events, "voicepacks.changed") == [] and list(root.iterdir()) == []
    finally:
        await svc.stop()


async def test_only_one_import_runs_at_a_time(tmp_path, no_keys, voices, monkeypatch):
    root, src = voices
    d = write_pack(src)
    svc, hub, events = await make_service(tmp_path)
    started, release = asyncio.Event(), asyncio.Event()
    loop = asyncio.get_running_loop()
    real = voicepack.import_folder

    def slow(path, replace=False):
        loop.call_soon_threadsafe(started.set)
        asyncio.run_coroutine_threadsafe(release.wait(), loop).result(5)
        return real(path, replace=replace)

    monkeypatch.setattr(voicepack, "import_folder", slow)
    try:
        first = asyncio.create_task(hub.handlers["voicepacks.import"]({"path": str(d)}, None))
        await asyncio.wait_for(started.wait(), 5)
        second = await hub.handlers["voicepacks.import"]({"path": str(d)}, None)
        assert second["ok"] is False and "Another voice is being imported" in second["error"]
        release.set()
        assert (await asyncio.wait_for(first, 5))["ok"] is True
    finally:
        release.set()
        await svc.stop()


async def test_a_character_voice_that_cannot_speak_says_why_and_the_reply_goes_down_the_order(tmp_path, no_keys, voices):
    root, _ = voices
    svc, hub, events = await make_service(tmp_path, provider="pocket", pocket_voice="ghost")
    try:
        assert "isn't imported" in svc._tts_unavailable_reason()
        st = hub.handlers["tts.status"]({}, None)
        assert st["chosen"] == "pocket" and st["speaking_with"] in (None, "kokoro", "sapi")
        assert st["speaking_with"] != "pocket"
    finally:
        await svc.stop()


async def test_a_service_with_a_character_voice_and_no_keys_makes_no_sound_and_starts_nothing(tmp_path, no_keys, voices):
    svc, hub, events = await make_service(tmp_path, provider="gptsovits", gptsovits_voice="ghost")
    try:
        assert svc.speech.decide(None)[0] is None                     # tests have no Kokoro and no Windows voice
        reply = await svc.speech.say("Hello there.")
        await asyncio.sleep(0.05)
        assert not svc.player.busy and reply.state.provider is None
    finally:
        await svc.stop()
