"""VoiceService with a fake core (no hotkeys, no sound effects, no keys)."""
import asyncio
import logging
import time
from pathlib import Path

import pytest

from connor import paths
from connor.config import SettingsStore
from connor.hub import Hub

WAV = paths.DATA / "cache" / "voice_test" / "sapi1.wav"
# this PC's own models, taken at import: during a test paths.MODELS is an empty folder (conftest)
WHISPER_DIR = paths.MODELS / "whisper"
HAVE_WHISPER = any(WHISPER_DIR.glob("models--mobiuslabsgmbh--faster-whisper-large-v3-turbo/snapshots/*/model.bin"))


def _make_sapi_wav() -> None:
    """Generate the test utterance with Windows SAPI if it isn't there yet."""
    if WAV.exists():
        return
    import subprocess
    import sys
    if sys.platform != "win32":
        return
    WAV.parent.mkdir(parents=True, exist_ok=True)
    ps = ("Add-Type -AssemblyName System.Speech; $s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
          f"$s.SetOutputToWaveFile('{WAV}'); "
          "$s.Speak(\"Hey Connor, what's the weather going to be like in Seattle tomorrow afternoon?\"); $s.Dispose()")
    subprocess.run(["powershell", "-NoProfile", "-Command", ps], check=False, timeout=60)


_make_sapi_wav()


class FakeCore:
    def __init__(self, hub, settings):
        self.hub = hub
        self.settings = settings
        self.http = None
        self.services = {}
        self.service_errors = {}


@pytest.fixture
def no_keys(monkeypatch, tmp_path):
    from connor import secrets
    monkeypatch.setattr(secrets, "get", lambda name: None)
    # isolate from the real data/cache (cached voice lists, usage counters)
    monkeypatch.setattr(paths, "CACHE", tmp_path / "cache")


async def make_service(tmp_path, engine="whisper", load_whisper=False):
    from connor.voice import service as vs
    hub = Hub()
    hub.bind_loop(asyncio.get_running_loop())
    events = []
    hub.on_event(lambda t, d: events.append((t, d)))
    st = SettingsStore(tmp_path / "settings.json")
    st.update({"general": {"sound_effects": False}, "stt": {"engine": engine}})
    svc = vs.create(FakeCore(hub, st))
    svc.hotkeys.start = lambda bindings: None
    if load_whisper:      # the real model, read where it's installed; an engine that's already there gets reused
        from connor.voice.stt_whisper import WhisperEngine
        svc.whisper = WhisperEngine(svc.s.stt.whisper_model, svc.s.stt.whisper_device, download_root=WHISPER_DIR)
    else:
        svc._start_whisper_load = lambda: None
    await svc.start()
    return svc, hub, events


@pytest.mark.asyncio
async def test_commands_without_keys(tmp_path, no_keys):
    svc, hub, events = await make_service(tmp_path)
    try:
        for cmd in ("ptt.start", "ptt.stop", "ptt.toggle", "tts.stop", "tts.speak", "voices.list",
                    "voices.preview", "audio.devices", "hotkey.record.start", "hotkey.record.cancel"):
            assert cmd in hub.handlers, cmd
        assert "interpreter.start" not in hub.handlers        # live translation is a module now
        r = await hub.handlers["voices.list"]({"provider": "azure"}, None)
        assert r["voices"] == [] and "not set" in r["error"]
        r = await hub.handlers["voices.list"]({"provider": "elevenlabs"}, None)
        assert r["voices"] == [] and "not set" in r["error"]
        r = await hub.handlers["tts.speak"]({"text": "hello"}, None)
        assert r["ok"] and r["spoken"] is False
        # Reply API is a silent no-op without providers
        reply = svc.open_reply("t1")
        reply.feed("Hello there. ")
        await reply.close()
        await svc.say("Timer done.")
        await svc.stop_speaking()
        assert svc.is_speaking is False
        assert hub.state["tts_ready"] is False
        notes = [d for t, d in events if t == "notify"]
        assert len(notes) == 1                     # notified once, not per call
    finally:
        await svc.stop()


@pytest.mark.asyncio
async def test_talk_mode_dispatch(tmp_path, no_keys):
    svc, hub, events = await make_service(tmp_path)
    calls = []
    for name in ("ptt_start", "ptt_stop", "ptt_toggle", "continuous_toggle"):
        setattr(svc, name, (lambda n: lambda: calls.append(n))(name))
    try:
        for cmd in ("talk.press", "talk.release", "listen.start", "listen.stop"):
            assert cmd in hub.handlers
        expected = {"hold": ["ptt_start", "ptt_stop"], "toggle": ["ptt_toggle"],
                    "continuous": ["continuous_toggle"]}
        for mode, want in expected.items():
            svc.core.settings.update({"hotkeys": {"talk_mode": mode}})
            calls.clear()
            hub.handlers["talk.press"]({}, None)
            hub.handlers["talk.release"]({}, None)
            assert calls == want, mode
            calls.clear()
            svc._on_hotkey("talk", "press")          # the global hotkey goes through the same path
            svc._on_hotkey("talk", "release")
            assert calls == want, mode
    finally:
        await svc.stop()


@pytest.mark.asyncio
async def test_continuous_arm_disarm_state(tmp_path, no_keys):
    svc, hub, events = await make_service(tmp_path)
    try:
        svc._continuous_want = True
        await svc._continuous_arm(open_mic=False)
        assert svc.listener is not None
        assert hub.state["listening"] and hub.state["continuous"] and not hub.state["hearing"]
        svc.ptt_start()                               # raw PTT is ignored while hands-free
        await asyncio.sleep(0.05)
        assert svc._ptt is None
        svc.listen_stop()
        for _ in range(100):
            if svc.listener is None and not hub.state["continuous"]:
                break
            await asyncio.sleep(0.01)
        assert svc.listener is None and not hub.state["listening"] and not hub.state["continuous"]
    finally:
        await svc.stop()


@pytest.mark.asyncio
@pytest.mark.skipif(not (WAV.exists() and HAVE_WHISPER), reason="needs test WAV + downloaded whisper model")
async def test_continuous_end_to_end_simulated_mic(tmp_path, no_keys):
    """SAPI WAV fed in real time through the continuous pipeline (no real mic)."""
    import numpy as np
    from connor.voice.stt_whisper import load_wav_16k
    svc, hub, events = await make_service(tmp_path, load_whisper=True)
    got = []

    async def cb(text, meta):
        got.append((text, meta))
    svc.on_utterance(cb)
    try:
        assert await svc._ensure_whisper() is not None
        svc._continuous_want = True
        await svc._continuous_arm(open_mic=False)
        lst = svc.listener
        speech = load_wav_16k(WAV)
        audio = np.concatenate([np.zeros(8000, np.float32), speech, np.zeros(16000 * 3, np.float32)])
        hearing = []
        hub.on_event(lambda t, d: hearing.append(d["hearing"]) if t == "state" else None)
        await feed_realtime(lst, audio)
        for _ in range(200):
            if any(t == "stt.final" for t, _ in events):
                break
            await asyncio.sleep(0.01)
        finals = [d for t, d in events if t == "stt.final"]
        assert len(finals) == 1, finals
        assert "weather" in finals[0]["text"].lower()
        assert got and got[0][1]["source"] == "continuous"
        assert True in hearing and hearing[-1] is False
        print(f"continuous e2e: {finals[0]} (endpoint {svc.s.stt.endpoint_silence_ms} ms incl.)")
        # end of speech -> text = endpoint silence + decode; should be well under 2 s on GPU
        assert finals[0]["ms"] < 2000
        # one-shot: the listening session ended at the endpoint (mic closed)
        assert svc.listener is None and not hub.state["continuous"] and not hub.state["listening"]
        assert svc._continuous_want is False
    finally:
        await svc.stop()


async def feed_realtime(lst, audio, chunk=320):
    t0 = time.perf_counter()
    for i in range(0, len(audio), chunk):
        delay = t0 + i / 16000 - time.perf_counter()
        if delay > 0:
            await asyncio.sleep(delay)
        lst.feed(audio[i:i + chunk])


class FakeMic:
    def __init__(self, feed):
        self.feed, self.started, self.stopped = feed, False, False

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True


class FakeAzureSession:
    instances = []

    def __init__(self, language, on_partial=None, phrases=None, profanity="masked"):
        self.phrases, self.profanity = phrases, profanity
        self.samples, self.started, self.finished, self.aborted, self.error = 0, False, False, False, None
        FakeAzureSession.instances.append(self)

    @property
    def seconds_pushed(self):
        return self.samples / 16000

    def push(self, a):
        if not (self.finished or self.aborted):
            self.samples += len(a)

    def start(self):
        self.started = True

    def finish(self, timeout=6.0):
        self.finished = True
        return "hey connor what's the weather"

    def abort(self):
        self.aborted = True


@pytest.mark.asyncio
@pytest.mark.skipif(not WAV.exists(), reason="needs the SAPI test WAV")
async def test_azure_only_gets_detected_speech_and_usage_is_tracked(tmp_path, no_keys, monkeypatch):
    import numpy as np
    from connor.voice import azure_common, stt_azure
    from connor.voice.stt_whisper import load_wav_16k
    monkeypatch.setattr(azure_common, "have_creds", lambda: True)
    monkeypatch.setattr(stt_azure, "AzureSTTSession", FakeAzureSession)
    FakeAzureSession.instances = []
    svc, hub, events = await make_service(tmp_path, engine="azure")
    mics = []
    svc.mic_factory = lambda feed: mics.append(FakeMic(feed)) or mics[-1]
    try:
        svc.core.settings.update({"hotkeys": {"talk_mode": "continuous"}})
        svc.talk_pressed()
        for _ in range(100):
            if svc.listener is not None:
                break
            await asyncio.sleep(0.01)
        lst = svc.listener
        assert mics and mics[0].started and hub.state["continuous"]
        # 2 s of silence: nothing is sent anywhere
        await feed_realtime(lst, np.zeros(32000, np.float32))
        lst.drain()
        assert FakeAzureSession.instances == []
        speech = load_wav_16k(WAV)
        await feed_realtime(lst, np.concatenate([speech, np.zeros(16000 * 2, np.float32)]))
        for _ in range(300):
            if any(t == "stt.final" for t, _ in events):
                break
            await asyncio.sleep(0.01)
        assert len(FakeAzureSession.instances) == 1
        sess = FakeAzureSession.instances[0]
        assert sess.started and sess.finished
        # streamed = pre-roll + speech + endpoint tail, never the 2 s of leading silence
        assert sess.seconds_pushed < len(speech) / 16000 + 1.3
        assert mics[0].stopped and svc.listener is None and not hub.state["continuous"]
        finals = [d for t, d in events if t == "stt.final"]
        assert finals and finals[0]["engine"] == "azure"
        usage = [d for t, d in events if t == "stt.usage"]
        assert usage and usage[-1]["azure_seconds_session"] == pytest.approx(sess.seconds_pushed, abs=0.1)
        assert (tmp_path / "cache" / "azure_stt_usage.json").exists()
        assert hub.handlers["stt.usage"]({}, None)["azure_seconds_month"] > 0
    finally:
        await svc.stop()


@pytest.mark.asyncio
async def test_armed_session_times_out_without_speech(tmp_path, no_keys, monkeypatch):
    import numpy as np
    svc, hub, events = await make_service(tmp_path)
    svc.mic_factory = FakeMic
    try:
        from connor.voice import service as vs
        monkeypatch.setattr(vs, "NO_SPEECH_TIMEOUT_S", 0.4)       # the fixed 8 s, shortened for the test
        svc.listen_start()
        for _ in range(100):
            if svc.listener is not None:
                break
            await asyncio.sleep(0.01)
        await feed_realtime(svc.listener, np.zeros(16000, np.float32))
        for _ in range(100):
            if svc.listener is None and not hub.state["listening"]:
                break
            await asyncio.sleep(0.01)
        assert svc.listener is None and not svc._continuous_want and not hub.state["listening"]
    finally:
        await svc.stop()


@pytest.mark.asyncio
async def test_talk_press_while_armed_cancels(tmp_path, no_keys):
    svc, hub, events = await make_service(tmp_path)
    svc.mic_factory = FakeMic
    try:
        svc.core.settings.update({"hotkeys": {"talk_mode": "continuous"}})
        svc.talk_pressed()
        for _ in range(100):
            if svc.listener is not None:
                break
            await asyncio.sleep(0.01)
        mic = svc.listener.mic
        svc.talk_pressed()
        for _ in range(100):
            if mic.stopped and not hub.state["continuous"]:
                break
            await asyncio.sleep(0.01)
        assert svc.listener is None and mic.stopped and not hub.state["continuous"]
    finally:
        await svc.stop()


@pytest.mark.asyncio
async def test_barge_in_monitor_only_while_answering_a_voice_turn(tmp_path, no_keys):
    svc, hub, events = await make_service(tmp_path)
    svc.mic_factory = FakeMic
    try:
        svc.core.settings.update({"hotkeys": {"talk_mode": "continuous"}})
        # Connor speaking without a preceding voice turn: no monitor (mic stays closed)
        svc.speech._busy = True
        await svc._on_speaking(True)
        await asyncio.sleep(0.05)
        assert svc.listener is None
        # reply to a voice turn: monitor opens while speaking...
        svc._monitor_turn_until = time.monotonic() + 60
        await svc._on_speaking(True)
        for _ in range(100):
            if svc.listener is not None:
                break
            await asyncio.sleep(0.01)
        assert svc._listen_kind == "monitor" and svc.listener.barge_enabled
        assert not hub.state["continuous"]          # not an armed session
        mic = svc.listener.mic
        # ...and closes shortly after Connor stops speaking
        svc.speech._busy = False
        await svc._on_speaking(False)
        for _ in range(150):
            if svc.listener is None and mic.stopped:
                break
            await asyncio.sleep(0.01)
        assert svc.listener is None and mic.stopped
        assert svc._monitor_turn_until == 0.0        # turn over (not thinking)
    finally:
        await svc.stop()


@pytest.mark.asyncio
async def test_thinking_sound_respects_settings(tmp_path, no_keys):
    svc, hub, events = await make_service(tmp_path)           # sound_effects off
    try:
        svc._arm_thinking()
        assert not svc.thinking.active
        svc.core.settings.update({"general": {"sound_effects": True}, "tts": {"thinking_sound": False}})
        svc._arm_thinking()
        assert not svc.thinking.active
        svc.core.settings.update({"tts": {"thinking_sound": True}})
        svc._play_fx = lambda kind, tag="": None
        svc._arm_thinking()
        assert svc.thinking.active
        await svc.stop_speaking()                             # user action cancels it
        assert not svc.thinking.active
    finally:
        await svc.stop()


@pytest.mark.asyncio
async def test_a_new_turn_clearing_the_old_reply_keeps_the_thinking_sound(tmp_path, no_keys):
    """Every voice turn does this right after the sound is armed, so it never played."""
    svc, hub, events = await make_service(tmp_path)
    svc._play_fx = lambda kind, tag="": None
    try:
        svc.core.settings.update({"general": {"sound_effects": True}, "tts": {"thinking_sound": True}})
        svc._arm_thinking()
        await svc.stop_speaking(keep_thinking=True)
        assert svc.thinking.active
        await svc.stop_speaking()
        assert not svc.thinking.active
    finally:
        await svc.stop()


@pytest.mark.asyncio
async def test_thinking_sound_plays_while_the_turn_runs_and_says_how_it_ended(tmp_path, no_keys, caplog):
    svc, hub, events = await make_service(tmp_path)
    played = []
    svc._play_fx = lambda kind, tag="": played.append((kind, tag))
    try:
        svc.core.settings.update({"general": {"sound_effects": True}, "tts": {"thinking_sound": True, "thinking_sound_delay_ms": 0}})
        await hub.set_state(thinking=True)
        with caplog.at_level(logging.INFO, logger="connor.voice.service"):
            svc._arm_thinking()
            for _ in range(100):
                if played:
                    break
                await asyncio.sleep(0.01)
            assert played == [("thinking", "thinking")]
            await hub.set_state(thinking=False)
            await asyncio.wait_for(svc._thinking_task, 2)
        assert "thinking sound: 1 blip(s), stopped: done" in caplog.text
    finally:
        await svc.stop()


@pytest.mark.asyncio
async def test_settings_change_rebinds_hotkeys(tmp_path, no_keys):
    svc, hub, events = await make_service(tmp_path)
    seen = []
    svc.hotkeys.set_bindings = lambda b: seen.append(b)
    try:
        svc.core.settings.update({"hotkeys": {"talk": "ctrl+alt+t"}})
        for _ in range(50):
            if seen:
                break
            await asyncio.sleep(0.01)
        assert seen and seen[-1]["talk"] == "ctrl+alt+t"
    finally:
        await svc.stop()


@pytest.mark.asyncio
@pytest.mark.skipif(not (WAV.exists() and HAVE_WHISPER), reason="needs test WAV + downloaded whisper model")
async def test_whisper_utterance_end_to_end(tmp_path, no_keys):
    from connor.voice.service import _PttSession
    from connor.voice.stt_whisper import load_wav_16k
    svc, hub, events = await make_service(tmp_path, load_whisper=True)
    got = []

    async def cb(text, meta):
        got.append((text, meta))
    svc.on_utterance(cb)
    try:
        assert await svc._ensure_whisper() is not None
        audio = load_wav_16k(WAV)
        for _ in range(3):
            await svc._finish_utterance(_PttSession("whisper"), audio, time.perf_counter())
        await asyncio.sleep(0.05)
        finals = [d for t, d in events if t == "stt.final"]
        print("latencies ms:", [f["ms"] for f in finals])
        assert len(finals) == 3 and "weather" in finals[0]["text"].lower()
        assert finals[0]["engine"] == "whisper" and min(f["ms"] for f in finals) < 1500
        assert got and got[0][1]["source"] == "ptt"
        print("whisper e2e:", finals[0], svc.whisper.device)
    finally:
        await svc.stop()
