"""The voice service's Pocket commands against stand-ins (no pip, no download, no worker process)."""
import asyncio

import pytest

from connor import paths
from connor.config import SettingsStore
from connor.hub import Hub
from connor.voice import pocket_install as pi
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
    if svc._pt_task is not None:
        await asyncio.wait_for(svc._pt_task, 5)
    await asyncio.sleep(0.05)


async def test_the_commands_exist_and_the_status_states_the_costs(tmp_path, no_keys):
    svc, hub, events = await make_service(tmp_path)
    try:
        for cmd in ("pocket.status", "pocket.install", "pocket.remove"):
            assert cmd in hub.handlers, cmd
        st = hub.handlers["pocket.status"]({}, None)
        assert st == {"engine": "pocket", "installed": False, "pinned": True, "supported": pi.python_ok(),
                      "selected": False, "loaded": False, "loading": False, "error": "", "busy": "", "installing": False,
                      "removing": False, "download_mb": pi.DOWNLOAD_MB, "disk_mb": pi.DISK_MB,
                      "need_free_mb": pi.NEED_FREE_MB, "ram_mb": pi.RAM_MB, "voice": ""}
        assert pi.DOWNLOAD_MB and pi.DISK_MB and pi.RAM_MB and pi.NEED_FREE_MB >= pi.DISK_MB
        assert svc.tts_providers["pocket"] is svc.pocket
        assert hub.handlers["tts.status"]({}, None)["available"]["pocket"] is False       # not installed: not available
    finally:
        await svc.stop()


async def test_status_says_when_this_python_cannot_run_pocket_or_the_pins_are_missing(tmp_path, no_keys, monkeypatch):
    svc, hub, events = await make_service(tmp_path)
    try:
        monkeypatch.setattr(pi, "python_ok", lambda version=None: False)
        monkeypatch.setattr(pi, "pinned", lambda: False)
        st = hub.handlers["pocket.status"]({}, None)
        assert st["supported"] is False and st["pinned"] is False
    finally:
        await svc.stop()


async def test_install_reports_progress_one_at_a_time_and_the_choice_then_speaks(tmp_path, no_keys, monkeypatch):
    state = {"installed": False, "gate": asyncio.Event()}
    monkeypatch.setattr(SapiTTS, "available", lambda self: False)
    monkeypatch.setattr(pi, "installed", lambda models=None, tools=None: state["installed"])
    loop = asyncio.get_running_loop()

    def fake_install(progress=None, **kw):
        progress({"stage": "pip", "percent": 10, "message": "downloading the speech packages: 3 of 50"})
        asyncio.run_coroutine_threadsafe(state["gate"].wait(), loop).result(5)
        state["installed"] = True
        progress({"stage": "done", "percent": 100, "message": "installed (1110 MB)"})
        return {"ok": True}

    monkeypatch.setattr(pi, "install", fake_install)
    svc, hub, events = await make_service(tmp_path, provider="pocket")
    try:
        warmed = []

        async def fake_warmup():
            warmed.append(1)
        monkeypatch.setattr(svc.pocket, "warmup", fake_warmup)
        assert hub.handlers["tts.status"]({}, None)["speaking_with"] is None
        assert await hub.handlers["pocket.install"]({}, None) == {"ok": True, "started": True, "running": True}
        assert hub.handlers["pocket.status"]({}, None)["installing"] is True
        assert (await hub.handlers["pocket.install"]({}, None))["started"] is False          # one at a time
        assert (await hub.handlers["pocket.remove"]({}, None))["started"] is False           # not while installing
        state["gate"].set()
        await settle(svc)
        assert [p["stage"] for p in of(events, "pocket.install")] == ["pip", "done"]
        st = hub.handlers["pocket.status"]({}, None)
        assert st["installed"] and not st["installing"] and st["busy"] == "" and st["selected"] is True
        assert of(events, "pocket.status")[-1]["installed"] is True
        assert hub.handlers["tts.status"]({}, None)["available"]["pocket"] is True
        assert hub.handlers["tts.status"]({}, None)["speaking_with"] == "pocket"
        assert warmed                                                    # it starts loading as it becomes the voice
    finally:
        await svc.stop()


async def test_a_failed_install_says_why_in_plain_words_and_can_be_tried_again(tmp_path, no_keys, monkeypatch):
    calls = []

    def fake_install(progress=None, **kw):
        calls.append(1)
        if len(calls) == 1:
            raise pi.InstallError("Not enough disk space: 2000 MB needed, 300 MB free.")
        return {"ok": True}

    monkeypatch.setattr(pi, "install", fake_install)
    svc, hub, events = await make_service(tmp_path)
    try:
        await hub.handlers["pocket.install"]({}, None)
        await settle(svc)
        assert of(events, "pocket.install")[-1] == {"stage": "error", "percent": 0,
                                                    "message": "Not enough disk space: 2000 MB needed, 300 MB free."}
        assert hub.handlers["pocket.status"]({}, None)["busy"] == ""
        assert (await hub.handlers["pocket.install"]({}, None))["started"] is True
        await settle(svc)
        assert len(calls) == 2
    finally:
        await svc.stop()


async def test_remove_ends_the_worker_before_its_files_are_deleted(tmp_path, no_keys, monkeypatch):
    order = []
    monkeypatch.setattr(pi, "installed", lambda models=None, tools=None: False)

    async def fake_stop():
        order.append("worker stopped")
    monkeypatch.setattr(pi, "uninstall", lambda progress=None, **kw: order.append("files deleted") or {"ok": True, "removed": True})
    svc, hub, events = await make_service(tmp_path)
    monkeypatch.setattr(svc.pocket, "stop_worker", fake_stop)
    try:
        await hub.handlers["pocket.remove"]({}, None)
        assert hub.handlers["pocket.status"]({}, None)["removing"] is True
        await settle(svc)
        assert order == ["worker stopped", "files deleted"]
        assert of(events, "pocket.status")[-1]["installed"] is False
    finally:
        await svc.stop()


async def test_a_changed_setting_is_another_try_after_a_failure(tmp_path, no_keys):
    svc, hub, events = await make_service(tmp_path, provider="pocket")
    try:
        svc.pocket._disabled = "Pocket couldn't start. Remove it and install it again in the Voice tab."
        assert hub.handlers["pocket.status"]({}, None)["error"]
        await svc.core.settings.update_async({"tts": {"rate": "+10%"}}) if hasattr(svc.core.settings, "update_async") else svc.core.settings.update({"tts": {"rate": "+10%"}})
        await asyncio.sleep(0.1)
        assert hub.handlers["pocket.status"]({}, None)["error"] == ""
    finally:
        await svc.stop()


async def test_voices_list_knows_pocket_and_says_when_it_is_not_installed(tmp_path, no_keys):
    svc, hub, events = await make_service(tmp_path)
    try:
        r = await hub.handlers["voices.list"]({"provider": "pocket"}, None)
        assert r["provider"] == "pocket" and r["voices"] == [] and "isn't installed" in r["error"]
        r = await hub.handlers["voices.preview"]({"provider": "pocket", "voice_id": "builtin:alba"}, None)
        assert r["ok"] is False and "isn't installed" in r["error"]                     # said, not spoken
    finally:
        await svc.stop()


async def test_try_waits_for_pocket_to_load_before_it_speaks(tmp_path, no_keys, monkeypatch):
    svc, hub, events = await make_service(tmp_path)
    try:
        order = []

        async def fake_warmup():
            order.append("warmup")
        monkeypatch.setattr(svc.pocket, "warmup", fake_warmup)
        monkeypatch.setattr(svc.pocket, "available", lambda: order.append("available") or False)
        r = await hub.handlers["voices.preview"]({"provider": "pocket", "voice_id": "builtin:alba", "text": "Hi."}, None)
        assert order == ["warmup", "available"] and r["ok"] is False        # it looked only after the load
    finally:
        await svc.stop()
