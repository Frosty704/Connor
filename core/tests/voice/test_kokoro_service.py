"""The voice service's Kokoro commands and the speaking-with status, against stand-ins (no pip, no download)."""
import asyncio
import threading

import pytest

from connor import paths
from connor.config import SettingsStore
from connor.hub import Hub
from connor.voice import kokoro_install as kk
from connor.voice.tts_base import TTSError
from connor.voice.tts_sapi import SapiTTS


class FakeCore:
    def __init__(self, hub, settings):
        self.hub, self.settings, self.http = hub, settings, None
        self.services, self.service_errors = {}, {}


@pytest.fixture
def no_keys(monkeypatch, tmp_path):
    from connor import secrets
    monkeypatch.setattr(secrets, "get", lambda name: None)
    monkeypatch.setattr(paths, "CACHE", tmp_path / "cache")


async def make_service(tmp_path, **tts):
    from connor.voice import service as vs
    hub = Hub()
    hub.bind_loop(asyncio.get_running_loop())
    events = []
    hub.on_event(lambda t, d: events.append((t, d)))
    st = SettingsStore(tmp_path / "settings.json")
    st.update({"general": {"sound_effects": False}, "stt": {"engine": "whisper"}, **({"tts": tts} if tts else {})})
    svc = vs.create(FakeCore(hub, st))
    svc.hotkeys.start = lambda bindings: None
    svc._start_whisper_load = lambda: None
    await svc.start()
    return svc, hub, events


def of(events, kind):
    return [d for t, d in events if t == kind]


async def settle(svc):
    if svc._kk_task is not None:
        await asyncio.wait_for(svc._kk_task, 5)
    await asyncio.sleep(0.05)


# ------------------------------------------------------------------ status
async def test_the_commands_exist_and_status_states_the_costs(tmp_path, no_keys, monkeypatch):
    monkeypatch.setattr(kk, "pinned", lambda: True)
    svc, hub, events = await make_service(tmp_path)
    try:
        for cmd in ("kokoro.status", "kokoro.install", "kokoro.remove", "tts.status"):
            assert cmd in hub.handlers, cmd
        st = hub.handlers["kokoro.status"]({}, None)
        assert st == {"engine": "kokoro", "installed": False, "pinned": True, "supported": True,
                      "selected": False, "loaded": False,
                      "error": "", "busy": "", "installing": False, "removing": False, "download_mb": kk.DOWNLOAD_MB,
                      "disk_mb": kk.DISK_MB, "need_free_mb": kk.NEED_FREE_MB, "ram_mb": kk.RAM_MB,
                      "voice": "af_heart"}
        assert kk.DOWNLOAD_MB and kk.DISK_MB and kk.RAM_MB and kk.NEED_FREE_MB >= kk.DISK_MB
    finally:
        await svc.stop()


async def test_status_says_when_this_python_is_too_new_for_kokoro(tmp_path, no_keys, monkeypatch):
    monkeypatch.setattr(kk, "pinned", lambda: True)
    svc, hub, events = await make_service(tmp_path)
    try:
        assert hub.handlers["kokoro.status"]({}, None)["supported"] is True
        monkeypatch.setattr(kk, "python_ok", lambda: False)
        st = hub.handlers["kokoro.status"]({}, None)
        assert st["supported"] is False and st["pinned"] is True
    finally:
        await svc.stop()


async def test_speaking_with_follows_what_can_speak_and_is_announced_when_it_changes(tmp_path, no_keys, monkeypatch):
    monkeypatch.setattr(SapiTTS, "available", lambda self: True)
    installed = {"v": False}
    monkeypatch.setattr(kk, "installed", lambda models=None: installed["v"])
    svc, hub, events = await make_service(tmp_path)
    try:
        st = hub.handlers["tts.status"]({}, None)
        assert (st["chosen"], st["speaking_with"], st["enabled"]) == ("azure", "sapi", True)    # no key: Windows
        assert {k: v for k, v in st["available"].items() if k in ("azure", "elevenlabs", "kokoro", "sapi")} == {
            "azure": False, "elevenlabs": False, "kokoro": False, "sapi": True}
        assert st["available"]["gptsovits"] is False                   # the character engines are listed too, and can't speak here
        installed["v"] = True
        svc.kokoro.reset()
        await svc._update_ready()
        assert hub.handlers["tts.status"]({}, None)["speaking_with"] == "kokoro"
        assert [d["speaking_with"] for d in of(events, "tts.status")][-1] == "kokoro"      # the tab is told
        n = len(of(events, "tts.status"))
        await svc._update_ready()
        assert len(of(events, "tts.status")) == n                                          # and only when it changed
        assert hub.state["tts_ready"] is True                                              # there is always a voice
    finally:
        await svc.stop()


async def test_choosing_kokoro_that_is_not_installed_still_speaks_with_windows(tmp_path, no_keys, monkeypatch):
    monkeypatch.setattr(SapiTTS, "available", lambda self: True)
    svc, hub, events = await make_service(tmp_path, provider="kokoro")
    try:
        st = hub.handlers["tts.status"]({}, None)
        assert (st["chosen"], st["speaking_with"]) == ("kokoro", "sapi")
        assert hub.handlers["kokoro.status"]({}, None)["selected"] is True
    finally:
        await svc.stop()


# ------------------------------------------------------------------ install and remove
async def test_install_reports_progress_once_at_a_time_and_updates_who_speaks(tmp_path, no_keys, monkeypatch):
    state = {"installed": False, "gate": asyncio.Event()}
    monkeypatch.setattr(SapiTTS, "available", lambda self: False)
    monkeypatch.setattr(kk, "installed", lambda models=None: state["installed"])
    monkeypatch.setattr(kk, "pinned", lambda: True)
    loop = asyncio.get_running_loop()

    def fake_install(progress=None, **kw):
        progress({"stage": "pip", "percent": 10, "message": "installing the speech packages"})
        asyncio.run_coroutine_threadsafe(state["gate"].wait(), loop).result(5)          # held until the test lets go
        progress({"stage": "download", "percent": 60, "message": "downloading the voice model: 100 / 354 MB"})
        state["installed"] = True
        progress({"stage": "done", "percent": 100, "message": "installed (337 MB of voice files)"})
        return {"ok": True}

    monkeypatch.setattr(kk, "install", fake_install)
    svc, hub, events = await make_service(tmp_path)
    svc.kokoro._factory = lambda model, voices: object()           # the warm-up after the install loads a stand-in
    try:
        assert hub.state["tts_ready"] is False and hub.handlers["tts.status"]({}, None)["speaking_with"] is None
        assert await hub.handlers["kokoro.install"]({}, None) == {"ok": True, "started": True, "running": True}
        assert hub.handlers["kokoro.status"]({}, None)["installing"] is True
        again = await hub.handlers["kokoro.install"]({}, None)
        assert again == {"ok": True, "started": False, "running": True}                  # one at a time
        removing = await hub.handlers["kokoro.remove"]({}, None)
        assert removing["started"] is False                                             # not while installing
        state["gate"].set()
        await settle(svc)
        prog = of(events, "kokoro.install")
        assert [p["stage"] for p in prog] == ["pip", "download", "done"] and prog[-1]["percent"] == 100
        st = hub.handlers["kokoro.status"]({}, None)
        assert st["installed"] and not st["installing"] and st["busy"] == ""
        assert of(events, "kokoro.status")[-1]["installed"] is True
        assert hub.handlers["tts.status"]({}, None)["speaking_with"] == "kokoro"        # no key: it speaks now
        assert hub.state["tts_ready"] is True
    finally:
        await svc.stop()


async def test_a_failed_install_says_why_in_plain_words_and_can_be_tried_again(tmp_path, no_keys, monkeypatch):
    monkeypatch.setattr(SapiTTS, "available", lambda self: False)
    monkeypatch.setattr(kk, "pinned", lambda: True)
    calls = []

    def fake_install(progress=None, **kw):
        calls.append(1)
        if len(calls) == 1:
            raise kk.InstallError("Not enough disk space: 800 MB needed, 300 MB free.")
        return {"ok": True}

    monkeypatch.setattr(kk, "install", fake_install)
    svc, hub, events = await make_service(tmp_path)
    try:
        await hub.handlers["kokoro.install"]({}, None)
        await settle(svc)
        err = of(events, "kokoro.install")[-1]
        assert err == {"stage": "error", "percent": 0,
                       "message": "Not enough disk space: 800 MB needed, 300 MB free."}
        assert hub.handlers["kokoro.status"]({}, None)["busy"] == ""
        assert (await hub.handlers["kokoro.install"]({}, None))["started"] is True       # again, and it goes through
        await settle(svc)
        assert len(calls) == 2
    finally:
        await svc.stop()


async def test_remove_lets_go_of_the_model_first_and_then_who_speaks_changes(tmp_path, no_keys, monkeypatch):
    monkeypatch.setattr(SapiTTS, "available", lambda self: True)
    state = {"installed": True, "loaded_at_removal": None}
    monkeypatch.setattr(kk, "installed", lambda models=None: state["installed"])
    svc, hub, events = await make_service(tmp_path)
    loop_thread = threading.get_ident()
    threads = {"unload": []}
    real_unload = svc.kokoro.unload

    def unload():                                      # it cancels an asyncio timer: only the loop's thread may
        threads["unload"].append(threading.get_ident())
        real_unload()
    monkeypatch.setattr(svc.kokoro, "unload", unload)

    def fake_uninstall(progress=None, **kw):
        threads["uninstall"] = threading.get_ident()
        state["loaded_at_removal"] = svc.kokoro.loaded
        state["installed"] = False
        progress({"stage": "done", "percent": 100, "message": "removed"})
        return {"ok": True, "removed": True, "packages_left": False}

    monkeypatch.setattr(kk, "uninstall", fake_uninstall)
    try:
        svc.kokoro._k = object()                       # as if loaded
        assert hub.handlers["tts.status"]({}, None)["speaking_with"] == "kokoro"
        await hub.handlers["kokoro.remove"]({}, None)
        assert hub.handlers["kokoro.status"]({}, None)["removing"] is True
        await settle(svc)
        assert state["loaded_at_removal"] is False                                  # freed before the files went
        # every call, not just the last: reset() after the work calls unload() again on the loop
        assert threads["unload"] and set(threads["unload"]) == {loop_thread} != {threads["uninstall"]}
        assert hub.handlers["tts.status"]({}, None)["speaking_with"] == "sapi"
        assert of(events, "kokoro.status")[-1]["installed"] is False
    finally:
        await svc.stop()


# ------------------------------------------------------------------ voices
async def test_voices_list_and_preview_know_the_new_providers(tmp_path, no_keys, monkeypatch):
    monkeypatch.setattr(SapiTTS, "available", lambda self: True)
    svc, hub, events = await make_service(tmp_path)
    try:
        async def kokoro_voices(refresh=False):
            return [{"id": "af_heart", "name": "Heart", "locale": "en-US", "gender": "female", "styles": [],
                     "provider": "kokoro"}]

        async def sapi_voices(refresh=False):
            return [{"id": "tok", "name": "Zira", "locale": "en-US", "gender": "female", "styles": [],
                     "provider": "sapi"}]
        monkeypatch.setattr(svc.kokoro, "list_voices", kokoro_voices)
        monkeypatch.setattr(svc.sapi, "list_voices", sapi_voices)
        r = await hub.handlers["voices.list"]({"provider": "kokoro"}, None)
        assert r["provider"] == "kokoro" and r["voices"][0]["id"] == "af_heart"
        assert (await hub.handlers["voices.list"]({"provider": "sapi"}, None))["voices"][0]["name"] == "Zira"
        assert "unknown provider" in (await hub.handlers["voices.list"]({"provider": "nope"}, None))["error"]

        async def not_installed(refresh=False):
            raise TTSError("Kokoro isn't installed. Install it in the Voice tab.", "config")
        monkeypatch.setattr(svc.kokoro, "list_voices", not_installed)
        r = await hub.handlers["voices.list"]({"provider": "kokoro"}, None)
        assert r["voices"] == [] and "isn't installed" in r["error"]
        r = await hub.handlers["voices.preview"]({"provider": "kokoro", "voice_id": "af_heart"}, None)
        assert r["ok"] is False and "isn't installed" in r["error"]                    # said, not spoken
        spoken = []

        async def fake_preview(prov, voice, text, style=""):
            spoken.append((prov, voice, text))
        monkeypatch.setattr(svc.speech, "preview", fake_preview)
        r = await hub.handlers["voices.preview"]({"provider": "sapi", "voice_id": "tok", "text": "Hi"}, None)
        assert r["ok"] and spoken == [("sapi", "tok", "Hi")]
    finally:
        await svc.stop()


async def test_the_speech_test_button_speaks_with_whoever_can(tmp_path, no_keys, monkeypatch):
    monkeypatch.setattr(SapiTTS, "available", lambda self: True)
    svc, hub, events = await make_service(tmp_path)
    try:
        said = []

        async def fake_say(text):
            said.append(text)
        monkeypatch.setattr(svc, "say", fake_say)
        r = await hub.handlers["tts.speak"]({"text": "Testing"}, None)
        assert r["ok"] and r["spoken"] is True and r["provider"] == "sapi" and said == ["Testing"]
    finally:
        await svc.stop()
