"""The voice service's GPT-SoVITS commands, who speaks when SteamVR is connected, and the lines that start and stop the
server, against stand-ins (no pip, no download, no real server, no speech)."""
import asyncio
import json
from types import SimpleNamespace

import pytest

from connor import paths
from connor.config import SettingsStore
from connor.hub import Hub
from connor.voice import gptsovits_install as gi
from connor.voice import voicepack
from connor.voice.tts_sapi import SapiTTS

GPU = {"name": "Test card", "vram_mb": 16000, "cc": 8}


class FakeCore:
    def __init__(self, hub, settings):
        self.hub, self.settings, self.http = hub, settings, None
        self.services, self.service_errors = {}, {}


class FakeServer:
    """What the provider holds while the server 'runs'."""
    alive = True
    base = "http://127.0.0.1:1"

    def __init__(self):
        self.stopped = 0

    def stop(self):
        self.alive = False
        self.stopped += 1


class FakePocket:
    name = "pocket"
    sample_rate = 24000
    unavailable_reason = ""

    def available(self):
        return True


@pytest.fixture
def no_keys(monkeypatch, tmp_path):
    from connor import secrets
    monkeypatch.setattr(secrets, "get", lambda name: None)
    monkeypatch.setattr(paths, "CACHE", tmp_path / "cache")
    monkeypatch.setattr(gi, "gpu_info", lambda: GPU)


async def make_service(tmp_path, **tts):
    from connor.voice import service as vs
    hub = Hub()
    hub.bind_loop(asyncio.get_running_loop())
    events = []
    hub.on_event(lambda t, d: events.append((t, d)))
    st = SettingsStore(tmp_path / "settings.json")
    st.update({"general": {"sound_effects": False}, "stt": {"engine": "whisper"}, **({"tts": tts} if tts else {})})
    core = FakeCore(hub, st)
    svc = vs.create(core)
    svc.hotkeys.start = lambda bindings: None
    svc._start_whisper_load = lambda: None
    await svc.start()
    return svc, hub, events, core


def of(events, kind):
    return [d for t, d in events if t == kind]


async def settle(svc):
    if svc._gsv_task is not None:
        await asyncio.wait_for(svc._gsv_task, 5)
    await asyncio.sleep(0.05)


def make_existing(root):
    pkg = root / gi.PACKAGE
    for rel in gi.REQUIRED:
        f = pkg / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(b"x")
    (root / gi.MARKER).write_text(json.dumps({"package": gi.PACKAGE, "version": "v2Pro"}), encoding="utf-8")
    return root


def running(svc, monkeypatch, voice_ok=True):
    """As if the GPT-SoVITS server were up for a voice that exists."""
    srv = FakeServer()
    svc.gsv._srv = srv
    monkeypatch.setattr(svc.gsv, "installed", lambda: True)
    monkeypatch.setattr(voicepack, "unusable_reason", lambda vid, eng: "" if voice_ok else "No GPT-SoVITS voice is chosen.")
    return srv


# ------------------------------------------------------------------ status
async def test_the_commands_exist_and_status_states_every_cost_and_the_vr_default(tmp_path, no_keys):
    svc, hub, events, core = await make_service(tmp_path)
    try:
        for cmd in ("gptsovits.status", "gptsovits.install", "gptsovits.remove", "gptsovits.use_existing", "tts.status"):
            assert cmd in hub.handlers, cmd
        st = hub.handlers["gptsovits.status"]({}, None)
        assert st == {"engine": "gptsovits", "installed": False, "pinned": True, "supported": True, "unsupported": "", "gpu": "Test card",
                      "selected": False, "loaded": False, "loading": False, "error": "", "vr_blocked": False, "in_vr": True,
                      "busy": "", "installing": False, "removing": False, "own": True, "folder": "", "voice": "",
                      "download_mb": 8185, "disk_mb": 14100, "need_free_mb": 23000, "gpu_mb": 1900}
        assert core.settings.s.tts.gptsovits_in_vr is True and core.settings.s.tts.gptsovits_dir == ""
        assert "gptsovits" in hub.handlers["tts.status"]({}, None)["available"]
    finally:
        await svc.stop()


async def test_status_says_why_when_there_is_no_nvidia_card(tmp_path, no_keys, monkeypatch):
    monkeypatch.setattr(gi, "gpu_info", lambda: None)
    svc, hub, events, core = await make_service(tmp_path)
    try:
        st = hub.handlers["gptsovits.status"]({}, None)
        assert st["supported"] is False and "NVIDIA" in st["unsupported"] and st["gpu"] == ""
    finally:
        await svc.stop()


# ------------------------------------------------------------------ install and remove
async def test_install_reports_progress_one_at_a_time_and_the_status_follows(tmp_path, no_keys, monkeypatch):
    state = {"installed": False, "gate": asyncio.Event()}
    loop = asyncio.get_running_loop()

    def fake_install(progress=None, **kw):
        progress({"stage": "download", "percent": 30, "message": "downloading the voice engine: 2.5 / 8.2 GB"})
        asyncio.run_coroutine_threadsafe(state["gate"].wait(), loop).result(5)
        state["installed"] = True
        progress({"stage": "done", "percent": 100, "message": "installed (14.1 GB on disk)"})
        return {"ok": True}
    monkeypatch.setattr(gi, "install", fake_install)
    svc, hub, events, core = await make_service(tmp_path)
    monkeypatch.setattr(svc.gsv, "installed", lambda: state["installed"])
    try:
        assert await hub.handlers["gptsovits.install"]({}, None) == {"ok": True, "started": True, "running": True}
        assert hub.handlers["gptsovits.status"]({}, None)["installing"] is True
        assert (await hub.handlers["gptsovits.install"]({}, None))["started"] is False          # one at a time
        assert (await hub.handlers["gptsovits.remove"]({}, None))["started"] is False             # not while installing
        state["gate"].set()
        await settle(svc)
        assert [p["stage"] for p in of(events, "gptsovits.install")] == ["download", "done"]
        st = hub.handlers["gptsovits.status"]({}, None)
        assert st["installed"] and st["busy"] == "" and of(events, "gptsovits.status")[-1]["installed"] is True
    finally:
        await svc.stop()


async def test_a_failed_install_says_why_in_plain_words_and_can_be_tried_again(tmp_path, no_keys, monkeypatch):
    calls = []

    def fake_install(progress=None, **kw):
        calls.append(1)
        if len(calls) == 1:
            raise gi.InstallError("Not enough disk space: about 23 GB needed while it installs, 9.0 GB free.")
        return {"ok": True}
    monkeypatch.setattr(gi, "install", fake_install)
    svc, hub, events, core = await make_service(tmp_path)
    try:
        await hub.handlers["gptsovits.install"]({}, None)
        await settle(svc)
        assert of(events, "gptsovits.install")[-1] == {"stage": "error", "percent": 0,
                                                        "message": "Not enough disk space: about 23 GB needed while it installs, 9.0 GB free."}
        assert hub.handlers["gptsovits.status"]({}, None)["busy"] == ""
        assert (await hub.handlers["gptsovits.install"]({}, None))["started"] is True
        await settle(svc)
        assert len(calls) == 2
    finally:
        await svc.stop()


async def test_remove_stops_the_server_first_and_then_who_speaks_changes(tmp_path, no_keys, monkeypatch):
    monkeypatch.setattr(SapiTTS, "available", lambda self: True)
    svc, hub, events, core = await make_service(tmp_path, provider="gptsovits", gptsovits_voice="v")
    srv = running(svc, monkeypatch)
    order = []
    state = {"installed": True}

    def fake_uninstall(progress=None, **kw):
        order.append(("uninstall", srv.stopped, svc.gsv.ready))
        state["installed"] = False
        progress({"stage": "done", "percent": 100, "message": "removed"})
        return {"ok": True, "removed": True}
    monkeypatch.setattr(gi, "uninstall", fake_uninstall)
    monkeypatch.setattr(svc.gsv, "installed", lambda: state["installed"])
    try:
        assert svc.gsv.available()
        await hub.handlers["gptsovits.remove"]({}, None)
        assert hub.handlers["gptsovits.status"]({}, None)["removing"] is True
        await settle(svc)
        assert order == [("uninstall", 1, False)]                  # the process was gone before the files were
        assert not svc.gsv.available() and hub.handlers["tts.status"]({}, None)["speaking_with"] == "sapi"
        assert of(events, "gptsovits.status")[-1]["installed"] is False
    finally:
        await svc.stop()


async def test_an_install_the_owner_pointed_at_is_never_installed_over_or_removed(tmp_path, no_keys, monkeypatch):
    theirs = make_existing(tmp_path / "theirs")
    monkeypatch.setattr(gi, "install", lambda **k: pytest.fail("installed over a pointed-at folder"))
    monkeypatch.setattr(gi, "uninstall", lambda **k: pytest.fail("removed a pointed-at folder"))
    svc, hub, events, core = await make_service(tmp_path, gptsovits_dir=str(theirs))
    try:
        for cmd in ("gptsovits.install", "gptsovits.remove"):
            r = await hub.handlers[cmd]({}, None)
            assert r["ok"] is False and "Choose Use Connor's own first" in r["error"], r
        assert hub.handlers["gptsovits.status"]({}, None)["own"] is False
        assert svc._gsv_task is None
    finally:
        await svc.stop()


# ------------------------------------------------------------------ pointing at an install that exists
async def test_use_existing_checks_the_folder_saves_it_and_writes_nothing_into_it(tmp_path, no_keys):
    theirs = make_existing(tmp_path / "theirs")
    before = sorted((str(p), p.stat().st_size, p.stat().st_mtime_ns) for p in theirs.rglob("*") if p.is_file())
    svc, hub, events, core = await make_service(tmp_path)
    try:
        bad = await hub.handlers["gptsovits.use_existing"]({"path": str(tmp_path / "nowhere")}, None)
        assert bad == {"ok": False, "error": "That folder doesn't exist."} and core.settings.s.tts.gptsovits_dir == ""
        (tmp_path / "plain").mkdir()
        bad = await hub.handlers["gptsovits.use_existing"]({"path": str(tmp_path / "plain")}, None)
        assert bad["ok"] is False and ".connor-gptsovits.json" in bad["error"] and core.settings.s.tts.gptsovits_dir == ""
        ok = await hub.handlers["gptsovits.use_existing"]({"path": str(theirs)}, None)
        assert ok == {"ok": True, "folder": str(theirs)} and core.settings.s.tts.gptsovits_dir == str(theirs)
        await asyncio.sleep(0.1)
        st = hub.handlers["gptsovits.status"]({}, None)
        assert st["installed"] is True and st["own"] is False and st["folder"] == str(theirs)
        assert of(events, "gptsovits.status")[-1]["folder"] == str(theirs)
        back = await hub.handlers["gptsovits.use_existing"]({"path": ""}, None)          # back to Connor's own
        assert back == {"ok": True, "folder": ""} and core.settings.s.tts.gptsovits_dir == ""
        assert sorted((str(p), p.stat().st_size, p.stat().st_mtime_ns) for p in theirs.rglob("*") if p.is_file()) == before
    finally:
        await svc.stop()


async def test_a_saved_folder_that_stopped_being_an_install_is_not_rewritten(tmp_path, no_keys):
    svc, hub, events, core = await make_service(tmp_path, gptsovits_dir=str(tmp_path / "gone"))
    try:
        st = hub.handlers["gptsovits.status"]({}, None)
        assert st["installed"] is False and st["folder"] == str(tmp_path / "gone")
        assert core.settings.s.tts.gptsovits_dir == str(tmp_path / "gone")
    finally:
        await svc.stop()


async def test_changing_the_install_stops_the_server_that_is_running_from_the_old_one(tmp_path, no_keys, monkeypatch):
    svc, hub, events, core = await make_service(tmp_path)
    srv = running(svc, monkeypatch)
    try:
        theirs = make_existing(tmp_path / "theirs")
        await hub.handlers["gptsovits.use_existing"]({"path": str(theirs)}, None)
        for _ in range(40):
            if srv.stopped:
                break
            await asyncio.sleep(0.05)
        assert srv.stopped == 1 and svc.gsv._srv is None
    finally:
        await svc.stop()


# ------------------------------------------------------------------ SteamVR
async def test_in_vr_is_on_by_default_so_gptsovits_speaks_while_steamvr_is_connected(tmp_path, no_keys, monkeypatch):
    svc, hub, events, core = await make_service(tmp_path, provider="gptsovits", gptsovits_voice="v")
    svc.tts_providers["pocket"] = FakePocket()
    running(svc, monkeypatch)
    core.services["vr"] = SimpleNamespace(connected=True)
    try:
        assert svc._steamvr_connected() is True and svc.gsv.available()
        assert svc.speech.decide(None)[0] == "gptsovits"
    finally:
        await svc.stop()


async def test_with_in_vr_off_steamvr_connected_makes_pocket_speak_and_its_server_stops(tmp_path, no_keys, monkeypatch):
    svc, hub, events, core = await make_service(tmp_path, provider="gptsovits", gptsovits_voice="v", gptsovits_in_vr=False)
    svc.tts_providers["pocket"] = FakePocket()
    srv = running(svc, monkeypatch)
    vr = core.services["vr"] = SimpleNamespace(connected=False)
    try:
        assert svc.gsv.available() and svc.speech.decide(None)[0] == "gptsovits"           # SteamVR isn't running: it speaks
        vr.connected = True
        assert not svc.gsv.available() and svc.speech.decide(None) == ("pocket", "gptsovits unavailable")
        assert svc.speech.available()["gptsovits"] is False and svc.gsv.unavailable_reason.startswith("GPT-SoVITS is switched off while SteamVR")
        assert hub.handlers["gptsovits.status"]({}, None)["vr_blocked"] is True
        await svc.gsv.tick()                                                                  # the housekeeping tick
        assert srv.stopped == 1 and svc.gsv._srv is None                                      # the video memory goes back
        vr.connected = False
        assert svc.gsv.vr_blocked() is False
    finally:
        await svc.stop()


async def test_the_hubs_vr_state_counts_as_connected_too(tmp_path, no_keys):
    svc, hub, events, core = await make_service(tmp_path)
    try:
        assert svc._steamvr_connected() is False
        await hub.set_state(vr={"connected": True})
        assert svc._steamvr_connected() is True
        await hub.set_state(vr={"connected": False})
        assert svc._steamvr_connected() is False
    finally:
        await svc.stop()


async def test_switching_in_vr_off_while_in_vr_takes_effect_at_once_and_tells_the_tab(tmp_path, no_keys, monkeypatch):
    svc, hub, events, core = await make_service(tmp_path, provider="gptsovits", gptsovits_voice="v")
    svc.tts_providers["pocket"] = FakePocket()
    running(svc, monkeypatch)
    core.services["vr"] = SimpleNamespace(connected=True)
    try:
        assert hub.handlers["tts.status"]({}, None)["speaking_with"] == "gptsovits"
        core.settings.update({"tts": {"gptsovits_in_vr": False}})
        for _ in range(40):
            if of(events, "gptsovits.status") and of(events, "gptsovits.status")[-1]["vr_blocked"]:
                break
            await asyncio.sleep(0.05)
        assert of(events, "gptsovits.status")[-1]["vr_blocked"] is True and of(events, "gptsovits.status")[-1]["in_vr"] is False
        assert of(events, "tts.status")[-1]["speaking_with"] == "pocket"
    finally:
        await svc.stop()


# ------------------------------------------------------------------ starting and stopping the server
async def test_a_reply_and_the_talk_key_wake_it_when_it_is_the_chosen_voice_and_not_otherwise(tmp_path, no_keys, monkeypatch):
    svc, hub, events, core = await make_service(tmp_path, provider="gptsovits")
    woken = []
    monkeypatch.setattr(svc.gsv, "warm", lambda: woken.append(1))
    try:
        svc.open_reply("t1")
        assert woken == [1]
        svc._warm_gptsovits()
        assert woken == [1, 1]
        core.settings.update({"tts": {"enabled": False}})
        await asyncio.sleep(0.1)
        n = len(woken)
        svc.open_reply("t2")
        assert len(woken) == n                                       # spoken replies are off: nothing to load for
        core.settings.update({"tts": {"enabled": True, "provider": "kokoro"}})
        await asyncio.sleep(0.1)
        n = len(woken)
        svc.open_reply("t3")
        assert len(woken) == n                                       # another voice is chosen
    finally:
        await svc.stop()


async def test_stopping_the_service_stops_the_server(tmp_path, no_keys, monkeypatch):
    svc, hub, events, core = await make_service(tmp_path)
    srv = running(svc, monkeypatch)
    await svc.stop()
    assert srv.stopped == 1 and svc.gsv._srv is None


# ------------------------------------------------------------------ voices
async def test_the_voice_list_is_the_imported_gptsovits_voices_and_try_waits_for_the_server(tmp_path, no_keys, monkeypatch):
    svc, hub, events, core = await make_service(tmp_path, provider="gptsovits", gptsovits_voice="v")
    pack = SimpleNamespace(id="v", name="V One", engine="gptsovits", problem="")
    other = SimpleNamespace(id="p", name="Pocket one", engine="pocket", problem="")
    monkeypatch.setattr(svc.gsv, "_list_packs", lambda: [pack, other])
    spoken, waited = [], []

    async def fake_preview(prov, voice, text, style=""):
        spoken.append((prov, voice, text))

    async def fake_ready(timeout=90.0):
        waited.append(1)
        running(svc, monkeypatch)
        return True
    monkeypatch.setattr(svc.speech, "preview", fake_preview)
    monkeypatch.setattr(svc.gsv, "ensure_ready", fake_ready)
    try:
        r = await hub.handlers["voices.list"]({"provider": "gptsovits"}, None)
        assert [v["id"] for v in r["voices"]] == ["v"] and r["voices"][0]["provider"] == "gptsovits"
        r = await hub.handlers["voices.preview"]({"provider": "gptsovits", "voice_id": "v", "text": "Hi"}, None)
        assert r["ok"] and waited == [1] and spoken == [("gptsovits", "v", "Hi")]
    finally:
        await svc.stop()


async def test_try_says_why_in_plain_words_when_it_cant_speak(tmp_path, no_keys, monkeypatch):
    svc, hub, events, core = await make_service(tmp_path, provider="gptsovits", gptsovits_voice="v")
    spoken = []

    async def fake_preview(*a, **k):
        spoken.append(a)
    monkeypatch.setattr(svc.speech, "preview", fake_preview)
    try:
        r = await hub.handlers["voices.preview"]({"provider": "gptsovits", "voice_id": "v"}, None)
        assert r["ok"] is False and "isn't installed" in r["error"] and spoken == []
    finally:
        await svc.stop()


async def test_when_nothing_else_can_speak_the_reason_names_gptsovits(tmp_path, no_keys, monkeypatch):
    monkeypatch.setattr(SapiTTS, "available", lambda self: False)
    svc, hub, events, core = await make_service(tmp_path, provider="gptsovits", gptsovits_voice="v")
    try:
        assert "GPT-SoVITS isn't installed" in svc._tts_unavailable_reason()
    finally:
        await svc.stop()
