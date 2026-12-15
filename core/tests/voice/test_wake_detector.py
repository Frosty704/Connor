"""microWakeWord as the wake detector: the setting and its fallbacks, the privacy boundary, the cut of the
wake word, false wakes, Connor's own voice, the talk key, reserve_mic. Real listener, segmenter and worker
thread; fake detector, VAD, mic and recognizers. The real model on real clips:
tests/voice/wake_detector_check.py."""
import asyncio
import json
import logging
import types

import numpy as np
import pytest

from connor import paths
from connor.config import Settings, SettingsStore
from connor.hub import Hub
from connor.voice import tuning, wake_detector
from connor.voice.continuous import REQUEST_KEEP_MS, ContinuousListener, ListenerCallbacks
from connor.voice.vad import WINDOW, WINDOW_MS, Segmenter, SegmenterConfig
from connor.voice.wake_mode import BLOCKED_DETECTOR, BLOCKED_MSG, BLOCKED_NO_KEY

SR = 16000
PRIVATE = ("zucchini", "quartz", "lighthouse", "marmalade")
SPEECH = 0.9
QUIET = 0.0


class FakeCore:
    def __init__(self, hub_, st):
        self.hub, self.settings, self.http = hub_, st, None
        self.services, self.service_errors = {}, {}


class FakeMic:
    def __init__(self, feed):
        self.feed = feed

    def start(self):
        pass

    def stop(self):
        pass


class ScriptVad:
    """The speech probability of each window is whatever the window's own first sample says."""

    def prob(self, w):
        return float(w[0] != 0)


class FakeDetector:
    made: list = []

    def __init__(self, cutoff=0.9):
        self.cutoff, self.fire, self.heard = cutoff, False, []
        FakeDetector.made.append(self)

    def feed(self, w):
        self.heard.append(np.array(w, copy=True))
        fire, self.fire = self.fire, False
        return fire


class FakeWhisper:
    ready = True
    model_name, want_device, compute_type = "large-v3-turbo", "cuda", "int8_float16"

    def __init__(self):
        self.script, self.calls = [], []

    def unload(self):
        pass

    def transcribe(self, audio, language=None, hotwords=None, private=False, words=False, vad=True, speech_s=None):
        self.calls.append({"audio": np.array(audio, copy=True), "private": private, "speech_s": speech_s})
        return types.SimpleNamespace(text=self.script.pop(0) if self.script else "", words=None, dropped="",
                                     audio_s=1.0, speech_s=1.0, ms=5)


def windows(marker: float, n: int) -> np.ndarray:
    """n windows of one value, so a test can tell in the audio where each sample came from."""
    return np.full(n * WINDOW, marker, np.float32)


@pytest.fixture
async def env(monkeypatch, tmp_path, caplog):
    from connor import secrets
    from connor.voice import service as vs
    monkeypatch.setattr(secrets, "get", lambda name: None)
    monkeypatch.setattr(paths, "CACHE", tmp_path / "cache")
    monkeypatch.setattr(ContinuousListener, "__init__", _with_script_vad(ContinuousListener.__init__))
    FakeDetector.made = []
    caplog.set_level(logging.DEBUG)
    hub = Hub()
    hub.bind_loop(asyncio.get_running_loop())
    events: list = []
    hub.on_event(lambda t, d: events.append((t, json.loads(json.dumps(d, default=str)))))
    st = SettingsStore(tmp_path / "settings.json")
    monkeypatch.setattr(tuning, "MIN_SPEECH_MS", 64.0)            # short test audio: blips under 64 ms, not 250
    st.update({"general": {"sound_effects": False}, "stt": {"engine": "whisper", "endpoint_silence_ms": 96}})
    svc = vs.create(FakeCore(hub, st))
    svc.hotkeys.start = lambda b: None
    svc._start_whisper_load = lambda: None
    svc.mic_factory = FakeMic
    svc.wake.detector_factory = FakeDetector
    fw = FakeWhisper()
    svc.whisper = fw

    async def ensure():
        return fw
    svc._ensure_whisper = ensure
    agent: list = []

    async def on_utt(text, meta):
        agent.append((text, meta))
    svc.on_utterance(on_utt)
    earcons: list = []
    svc.play_earcon = earcons.append
    await svc.start()
    yield types.SimpleNamespace(svc=svc, hub=hub, st=st, events=events, agent=agent, whisper=fw, caplog=caplog,
                                earcons=earcons)
    await svc.stop()


def _with_script_vad(init):
    def wrapped(self, *a, **kw):
        init(self, *a, **{**kw, "vad_factory": ScriptVad})
    return wrapped


async def wake_on(env, **stt):
    env.st.update({"hotkeys": {"talk_mode": "wake"}, "stt": {"wake_detector": "microwakeword", **stt}})
    for _ in range(200):
        if env.svc.wake.running or env.svc.wake.blocked:
            break
        await asyncio.sleep(0.01)
    await settle(3)
    return env.svc.wake


async def settle(n=15):
    for _ in range(n):
        await asyncio.sleep(0.01)


async def feed(env, audio):
    lst = env.svc.wake.listener
    lst.feed(audio)
    await asyncio.to_thread(lst.drain)
    await settle()


def fire(env):
    FakeDetector.made[-1].fire = True


def notices(env):
    return [d for t, d in env.events if t == "notify"]


# ------------------------------------------------------------------ the setting
def test_transcription_stays_the_default_and_the_cutoff_is_0_9():
    s = Settings().stt
    assert s.wake_detector == "transcription" and s.wake_cutoff == 0.9


def test_a_saved_file_without_the_setting_keeps_transcription(tmp_path):
    p = tmp_path / "settings.json"
    p.write_text(json.dumps({"stt": {"wake_word": "Connor"}, "hotkeys": {"talk_mode": "wake"}}), encoding="utf-8")
    assert SettingsStore(p).s.stt.wake_detector == "transcription"


async def test_the_default_starts_no_detector_and_transcribes_as_before(env):
    wake = await wake_on(env, wake_detector="transcription")
    assert FakeDetector.made == [] and not wake.detecting and wake.listener.detector is None
    assert env.hub.state["wake_detector"] == "transcription"
    env.whisper.script = ["Connor what time is it"]
    await feed(env, np.concatenate([windows(SPEECH, 10), windows(QUIET, 6)]))
    assert [t for t, _ in env.agent] == ["what time is it"]


async def test_the_cutoff_reaches_the_detector_and_a_change_restarts_it(env):
    wake = await wake_on(env, wake_cutoff=0.8)
    assert wake.detecting and FakeDetector.made[-1].cutoff == 0.8
    assert wake.listener.detector is FakeDetector.made[-1]
    env.st.update({"stt": {"wake_cutoff": 0.7}})
    for _ in range(200):
        if FakeDetector.made[-1].cutoff == 0.7 and env.svc.wake.running:
            break
        await asyncio.sleep(0.01)
    assert env.svc.wake.listener.detector.cutoff == 0.7


def test_the_shipped_model_and_its_pin():
    assert wake_detector.MODEL_CONFIG.is_file() and wake_detector.MODEL_CONFIG.with_suffix(".tflite").is_file()
    req = (paths.CORE / "requirements.txt").read_text(encoding="utf-8")
    assert "pymicro-wakeword==2.5.0" in req and "pymicro-features==2.0.2" in req


@pytest.mark.parametrize("word,ok", [("Connor", True), ("connor", True), ("Hey Connor", True), ("hey, connor", True),
                                     ("Conor", True), ("Nova", False), ("Hey Nova", False), ("corner", False),
                                     ("Connor please", False), ("", False)])
def test_what_the_model_covers(word, ok):
    assert wake_detector.covers(word) is ok


# ------------------------------------------------------------------ fallbacks: a notice, never silence
async def test_another_wake_word_falls_back_with_a_notice(env):
    wake = await wake_on(env, wake_word="Nova")
    assert not wake.detecting and FakeDetector.made == [] and wake.running
    assert env.hub.state["wake_detector"] == "transcription" and "Nova" in env.hub.state["wake_note"]
    assert [n for n in notices(env) if "Transcription" in n["title"] and "Nova" in n["text"]]
    assert env.hub.handlers["wake.status"]({}, None)["detector"] == "transcription"
    env.whisper.script = ["Nova what time is it"]
    await feed(env, np.concatenate([windows(SPEECH, 10), windows(QUIET, 6)]))
    assert [t for t, _ in env.agent] == ["what time is it"]


async def test_a_renamed_assistant_falls_back_and_returning_uses_the_detector_again(env):
    wake = await wake_on(env)
    assert wake.detecting
    env.st.update({"general": {"assistant_name": "Nova"}})
    for _ in range(200):
        if env.svc.wake.running and not env.svc.wake.detecting:
            break
        await asyncio.sleep(0.01)
    assert not env.svc.wake.detecting and [n for n in notices(env) if "Nova" in n["text"]]
    env.st.update({"general": {"assistant_name": "Connor"}})
    for _ in range(200):
        if env.svc.wake.running and env.svc.wake.detecting:
            break
        await asyncio.sleep(0.01)
    assert env.svc.wake.detecting and env.hub.state["wake_note"] == ""


async def test_a_missing_package_falls_back_with_a_notice(env):
    def broken(cutoff):
        raise ImportError("no module")
    env.svc.wake.detector_factory = broken
    wake = await wake_on(env)
    assert wake.running and not wake.detecting and wake.listener.detector is None
    assert [n for n in notices(env) if "couldn't load" in n["text"]] and "couldn't load" in env.hub.state["wake_note"]


async def test_a_detector_that_breaks_falls_back_once_and_keeps_listening(env):
    wake = await wake_on(env)

    def boom(w):
        raise RuntimeError("native failure")
    wake.listener.detector.feed = boom
    wake.listener.feed(windows(QUIET, 30))
    for _ in range(300):
        if env.svc.wake.running and not env.svc.wake.detecting:
            break
        await asyncio.sleep(0.01)
    wake = env.svc.wake
    assert wake.running and not wake.detecting
    assert len([n for n in notices(env) if "stopped working" in n["text"]]) == 1
    assert env.hub.state["wake_detector"] == "transcription"


class FakeAzure:
    """Records every sample Azure is given, and when it was handed over."""
    made: list = []
    script: list = []

    def __init__(self, language=None, on_partial=None, phrases=None, profanity=None):
        self.on_partial, self.pushed, self.error, self.seconds_pushed = on_partial, [], None, 0.0
        FakeAzure.made.append(self)

    def prepare(self):
        pass

    def start(self):
        pass

    def push(self, a):
        self.pushed.append(np.array(a, copy=True))

    def finish(self):
        return FakeAzure.script.pop(0) if FakeAzure.script else ""

    def abort(self):
        pass


def heard_by_azure():
    return [a for s in FakeAzure.made for a in s.pushed]


@pytest.fixture
def azure(monkeypatch):
    from connor.voice import azure_common, stt_azure
    monkeypatch.setattr(azure_common, "have_creds", lambda: True)
    monkeypatch.setattr(stt_azure, "AzureSTTSession", FakeAzure)
    FakeAzure.made, FakeAzure.script = [], []


async def azure_engine(env, **stt):
    env.st.update({"stt": {"engine": "azure"}})
    await settle(3)
    return await wake_on(env, **stt)


async def test_azure_can_be_picked_and_says_what_to_do_with_transcription(env, azure):
    wake = await azure_engine(env, wake_detector="transcription")
    assert not wake.running and env.hub.state["wake"] == "blocked" and env.hub.state["wake_note"] == BLOCKED_MSG
    assert FakeDetector.made == [] and not wake.listener
    env.st.update({"stt": {"wake_detector": "microwakeword"}})         # the setting the blocked mode leads to
    for _ in range(100):
        if wake.running:
            break
        await asyncio.sleep(0.01)
    assert wake.running and wake.detecting and not wake.blocked and env.hub.state["wake"] == "waiting"
    assert env.hub.state["wake_note"] == ""


async def test_azure_needs_a_key_a_known_word_and_a_working_detector(env, azure, monkeypatch):
    from connor.voice import azure_common
    monkeypatch.setattr(azure_common, "have_creds", lambda: False)
    wake = await azure_engine(env)
    assert not wake.running and env.hub.state["wake_note"] == BLOCKED_NO_KEY
    monkeypatch.setattr(azure_common, "have_creds", lambda: True)
    env.st.update({"stt": {"wake_word": "Jarvis"}})
    await settle(10)
    await wake.restart()
    assert not wake.running and "Jarvis" in env.hub.state["wake_note"]

    def broken(cutoff):
        raise OSError("no model")
    wake.detector_factory = broken
    env.st.update({"stt": {"wake_word": ""}})             # the first failure itself has to block
    for _ in range(200):
        if env.hub.state["wake_note"] == BLOCKED_DETECTOR:
            break
        await asyncio.sleep(0.01)
    assert not wake.running and env.hub.state["wake"] == "blocked" and env.hub.state["wake_note"] == BLOCKED_DETECTOR
    assert not [n for n in notices(env) if "Transcription" in n["title"]]


async def test_on_azure_nothing_before_the_wake_reaches_azure_and_no_local_engine_loads(env, azure, monkeypatch):
    monkeypatch.setattr(env.svc, "_start_whisper_load", lambda: pytest.fail("Azure is the engine here"))
    wake = await azure_engine(env)
    assert wake.running and wake.detecting and wake.prompt_engine() == "azure"
    await feed(env, np.concatenate([windows(SPEECH, 10), windows(QUIET, 6)]))
    assert heard_by_azure() == [] and env.agent == [] and env.whisper.calls == []


async def test_on_azure_a_request_in_one_breath_is_cut_to_what_follows_the_wake(env, azure):
    wake = await azure_engine(env)
    FakeAzure.script = ["turn on the lamp"]
    before, request = 0.7, 0.8
    await feed(env, windows(before, 12))
    fire(env)
    await feed(env, np.concatenate([windows(SPEECH, 1), windows(request, 10), windows(QUIET, 6)]))
    for _ in range(100):
        if env.agent:
            break
        await asyncio.sleep(0.01)
    assert env.agent[0][0] == "turn on the lamp" and env.agent[0][1]["engine"] == "azure"
    sent = np.concatenate(heard_by_azure())
    assert np.isclose(sent, request).any() and (np.isclose(sent, before).sum() * 1000 / SR) <= REQUEST_KEEP_MS
    assert env.whisper.calls == [] and wake.running


async def test_on_azure_a_failed_request_goes_back_to_waiting_without_a_local_engine(env, azure):
    await azure_engine(env)
    FakeAzure.script = [""]
    await feed(env, windows(SPEECH, 3))
    fire(env)
    await feed(env, np.concatenate([windows(SPEECH, 10), windows(QUIET, 6)]))
    await settle(10)
    assert env.agent == [] and env.whisper.calls == []


async def test_on_azure_a_failed_request_after_a_pause_uses_no_local_engine_either(env, azure):
    await azure_engine(env)
    FakeAzure.script = [""]
    await feed(env, windows(QUIET, 3))
    fire(env)
    await feed(env, windows(QUIET, 6))                     # a bare wake, then the request streams to Azure
    assert env.svc.wake.gate.armed
    await feed(env, np.concatenate([windows(SPEECH, 10), windows(QUIET, 6)]))
    await settle(10)
    assert heard_by_azure() and env.agent == [] and env.whisper.calls == []


async def test_azure_for_the_request_with_a_local_engine_when_it_is_picked(env, azure):
    wake = await wake_on(env, wake_prompt_engine="azure")
    assert wake.detecting and wake.prompt_engine() == "azure" and env.hub.state["wake_note"] == ""
    FakeAzure.script = ["turn on the lamp"]
    env.whisper.script = ["local text"]
    await feed(env, windows(SPEECH, 3))
    fire(env)
    await feed(env, np.concatenate([windows(SPEECH, 10), windows(QUIET, 6)]))
    for _ in range(100):
        if env.agent:
            break
        await asyncio.sleep(0.01)
    assert env.agent[0][1]["engine"] == "azure"


async def test_the_talk_key_on_azure_opens_one_session_and_no_second_mic(env, azure, monkeypatch):
    wake = await azure_engine(env)
    monkeypatch.setattr(wake, "_open_capture", lambda: pytest.fail("the detector's listener already has the mic"))
    await wake.activate()
    await settle(3)
    FakeAzure.script = ["what time is it"]
    await feed(env, np.concatenate([windows(SPEECH, 10), windows(QUIET, 6)]))
    for _ in range(100):
        if env.agent:
            break
        await asyncio.sleep(0.01)
    assert env.agent[0] == ("what time is it", env.agent[0][1]) and env.agent[0][1]["engine"] == "azure"


async def test_the_browser_engine_hears_only_the_request(env, monkeypatch):
    pushed: list = []

    class Stream:
        seconds_pushed, error = 0.0, None

        def push(self, a):
            pushed.append(np.array(a, copy=True))

        def start(self):
            pass

        def finish(self):
            return "turn on the lamp"
    svc = env.svc
    monkeypatch.setattr(svc, "_effective_engine", lambda: "webspeech")
    monkeypatch.setattr(svc, "_stream_session", lambda engine, on_partial=None: Stream())
    monkeypatch.setattr(svc, "make_stream_listener", lambda: pytest.fail("the browser mustn't listen all the time"))
    monkeypatch.setattr(svc, "_start_whisper_load", lambda: pytest.fail("Whisper isn't the engine here"))
    env.st.update({"stt": {"engine": "webspeech"}})
    await settle(3)
    wake = await wake_on(env)
    assert wake.detecting
    await feed(env, np.concatenate([windows(0.2, 20), windows(QUIET, 6)]))        # speech before any wake
    assert not pushed
    await feed(env, windows(0.2, 3))
    fire(env)
    await feed(env, np.concatenate([windows(0.7, 10), windows(QUIET, 6)]))
    assert [t for t, _ in env.agent] == ["turn on the lamp"] and env.agent[0][1]["engine"] == "webspeech"
    kept = int(REQUEST_KEEP_MS / WINDOW_MS)
    assert len(pushed) == 1 and np.count_nonzero(np.isclose(pushed[0], 0.2)) <= kept * WINDOW
    assert np.count_nonzero(np.isclose(pushed[0], 0.7)) == 10 * WINDOW


# ------------------------------------------------------------------ the privacy boundary
async def test_nothing_is_transcribed_or_reported_before_the_wake(env):
    wake = await wake_on(env)
    for _ in range(3):
        await feed(env, np.concatenate([windows(SPEECH, 30), windows(QUIET, 6)]))
    assert env.whisper.calls == [] and env.agent == []
    assert env.hub.state["wake"] == "waiting" and not env.hub.state["listening"] and not env.hub.state["hearing"]
    assert not any(t == "state" and d.get("hearing") for t, d in env.events)
    assert not any(t.startswith("stt.") for t, _ in env.events)
    assert wake.listener.windows > 60


async def test_a_real_wake_passes_only_audio_from_after_the_cut(env):
    await wake_on(env)
    env.whisper.script = ["what time is it"]
    before, word, request = windows(0.3, 40), windows(0.5, 10), windows(0.8, 25)
    await feed(env, np.concatenate([before, word]))
    fire(env)                                                     # hears the next window: the last of the word
    await feed(env, np.concatenate([windows(0.5, 1), request, windows(QUIET, 6)]))
    assert len(env.whisper.calls) == 1 and env.whisper.calls[0]["private"]
    audio = env.whisper.calls[0]["audio"]
    assert not np.any(np.isclose(audio, 0.3))                     # the speech before it never reaches an engine
    kept = int(REQUEST_KEEP_MS / WINDOW_MS)
    assert np.count_nonzero(np.isclose(audio, 0.5)) == kept * WINDOW
    assert np.count_nonzero(np.isclose(audio, 0.8)) == 25 * WINDOW
    assert [t for t, _ in env.agent] == ["what time is it"] and env.agent[0][1]["source"] == "wake"
    assert env.hub.state["wake"] == "waiting" and not env.hub.state["listening"]


async def test_the_wake_word_said_again_at_the_start_is_not_sent(env):
    await wake_on(env)
    env.whisper.script = ["Connor, what time is it"]
    await feed(env, windows(SPEECH, 3))
    fire(env)
    await feed(env, np.concatenate([windows(SPEECH, 10), windows(QUIET, 6)]))
    assert [t for t, _ in env.agent] == ["what time is it"]


async def test_the_detector_logs_no_audio_and_no_text(env):
    await wake_on(env)
    env.whisper.script = ["what time is it"]
    await feed(env, np.concatenate([windows(0.3, 20), windows(QUIET, 6)]))
    await feed(env, windows(SPEECH, 3))
    fire(env)
    await feed(env, np.concatenate([windows(SPEECH, 10), windows(QUIET, 6)]))
    msgs = [r.getMessage() for r in env.caplog.records if "wake detected" in r.getMessage()]
    assert msgs == ["voice activation: wake detected"]
    blob = json.dumps(env.events).lower() + "\n".join(r.getMessage() for r in env.caplog.records).lower()
    assert not any(w in blob for w in PRIVATE)


async def test_no_segment_open_at_the_wake_keeps_only_the_short_tail(env):
    await wake_on(env)
    env.whisper.script = ["turn on the lamp"]
    await feed(env, windows(QUIET, 20))
    fire(env)
    await feed(env, windows(QUIET, 1))
    await feed(env, np.concatenate([windows(0.8, 12), windows(QUIET, 6)]))
    assert env.hub.state["wake"] == "waiting" and [t for t, _ in env.agent] == ["turn on the lamp"]


# ------------------------------------------------------------------ a false wake is cheap
async def test_a_false_wake_with_nothing_after_closes_with_no_turn(env, monkeypatch):
    monkeypatch.setattr(tuning, "WAKE_FOLLOW_S", 1.0)
    wake = await wake_on(env)
    await feed(env, windows(SPEECH, 4))
    fire(env)
    await feed(env, np.concatenate([windows(QUIET, 8)]))
    assert env.hub.state["wake"] == "active" and env.hub.state["listening"]
    assert env.earcons == ["listen_start"] and wake.gate.armed
    for _ in range(200):
        if env.hub.state["wake"] == "waiting":
            break
        await asyncio.sleep(0.01)
    assert env.hub.state["wake"] == "waiting" and not env.hub.state["listening"]
    assert env.earcons == ["listen_start", "continuous_off"]
    assert env.whisper.calls == [] and env.agent == []                # no engine ran, no turn started
    assert not any(t == "stt.final" for t, _ in env.events)


async def test_noise_after_a_false_wake_transcribed_to_nothing_closes_too(env, monkeypatch):
    """The engine hears only noise. The window must still close, or Connor shows "listening" for good."""
    monkeypatch.setattr(tuning, "WAKE_FOLLOW_S", 1.0)
    await wake_on(env)
    env.whisper.script = [""]
    await feed(env, windows(SPEECH, 3))
    fire(env)
    await feed(env, np.concatenate([windows(SPEECH, 8), windows(QUIET, 6)]))
    assert len(env.whisper.calls) == 1
    for _ in range(200):
        if env.hub.state["wake"] == "waiting":
            break
        await asyncio.sleep(0.01)
    assert env.hub.state["wake"] == "waiting" and not env.hub.state["listening"]
    assert env.agent == [] and env.earcons[-1] == "continuous_off"


async def test_a_bare_wake_then_a_pause_then_the_request(env):
    await wake_on(env)
    await feed(env, windows(SPEECH, 4))
    fire(env)
    await feed(env, windows(QUIET, 10))
    env.whisper.script = ["set a timer for ten minutes"]
    await feed(env, np.concatenate([windows(0.8, 12), windows(QUIET, 6)]))
    assert [t for t, _ in env.agent] == ["set a timer for ten minutes"]
    assert env.earcons == ["listen_start", "listen_stop"]


async def test_one_request_per_wake(env):
    await wake_on(env)
    env.whisper.script = ["what time is it", "the marmalade again"]
    await feed(env, windows(SPEECH, 3))
    fire(env)
    await feed(env, np.concatenate([windows(SPEECH, 10), windows(QUIET, 6)]))
    await feed(env, np.concatenate([windows(SPEECH, 10), windows(QUIET, 6)]))
    assert [t for t, _ in env.agent] == ["what time is it"] and len(env.whisper.calls) == 1


async def test_firing_again_while_listening_changes_nothing(env):
    await wake_on(env)
    env.whisper.script = ["what time is it, connor, please"]
    await feed(env, windows(SPEECH, 3))
    fire(env)
    await feed(env, windows(SPEECH, 10))
    fire(env)
    await feed(env, np.concatenate([windows(SPEECH, 10), windows(QUIET, 6)]))
    assert len(env.whisper.calls) == 1 and len(env.whisper.calls[0]["audio"]) >= 20 * WINDOW
    assert env.earcons.count("listen_start") == 1


# ------------------------------------------------------------------ Connor's own voice
async def test_connor_saying_its_own_name_does_not_wake_it(env):
    await wake_on(env)
    env.svc.player._queued = 480                                  # Connor is speaking
    await feed(env, windows(SPEECH, 3))
    fire(env)
    await feed(env, windows(SPEECH, 2))
    assert env.hub.state["wake"] == "waiting" and not env.svc.wake.gate.armed
    env.svc.player._queued = 0


async def test_the_echo_tail_of_connors_speech_does_not_wake_it(env):
    await wake_on(env)
    lst = env.svc.wake.listener
    now = {"t": 100.0}
    lst.clock = lambda: now["t"]
    env.svc.player._queued = 480
    await feed(env, windows(QUIET, 2))
    env.svc.player._queued = 0
    now["t"] += 0.1                                               # just stopped: the room still rings
    fire(env)
    await feed(env, windows(QUIET, 1))
    assert not env.svc.wake.gate.armed
    now["t"] += 1.0
    fire(env)
    await feed(env, windows(QUIET, 1))
    assert env.svc.wake.gate.armed


async def test_talking_over_connor_still_wakes_it(env):
    wake = await wake_on(env)
    env.svc.player._queued = 480
    wake.listener.barge.triggered = True                          # the barge-in check passed
    env.whisper.script = ["stop"]
    await feed(env, windows(SPEECH, 3))
    fire(env)
    await feed(env, windows(SPEECH, 2))
    env.svc.player._queued = 0
    await feed(env, np.concatenate([windows(SPEECH, 10), windows(QUIET, 6)]))
    assert [t for t, _ in env.agent] == ["stop"]


# ------------------------------------------------------------------ the talk key and the mic reservation
async def test_the_talk_key_opens_a_request_even_in_an_open_segment_without_what_came_before(env):
    await wake_on(env)
    env.whisper.script = ["open the calendar"]
    await feed(env, windows(0.3, 20))                              # someone is already talking
    env.svc.talk_pressed()
    await settle()
    await feed(env, np.concatenate([windows(0.8, 12), windows(QUIET, 6)]))
    assert [t for t, _ in env.agent] == ["open the calendar"]
    assert np.count_nonzero(np.isclose(env.whisper.calls[0]["audio"], 0.3)) <= int(REQUEST_KEEP_MS / WINDOW_MS) * WINDOW


async def test_a_reserved_mic_is_silence_to_the_detector(env):
    await wake_on(env)
    env.svc.reserve_mic("chatbox")
    await feed(env, windows(0.6, 4))
    det = FakeDetector.made[-1]
    assert all(not w.any() for w in det.heard[-4:])                # it heard zeros, not the speech
    env.svc.release_mic("chatbox")
    await feed(env, windows(0.6, 1))
    assert det.heard[-1].any()


async def test_the_detector_leaves_the_chatbox_alone_until_it_fires(env, monkeypatch):
    """The chatbox's own wake word stays on GatedSpeech and its own listener. All Connor's detector
    does to it is what any wake does: `listening` hands the mic to Connor for the follow-up window."""
    monkeypatch.setattr(tuning, "WAKE_FOLLOW_S", 1.0)
    await wake_on(env)
    assert not env.svc.mic_reserved() and not env.hub.state["listening"]
    await feed(env, windows(SPEECH, 3))
    fire(env)
    await feed(env, windows(QUIET, 1))
    assert env.hub.state["listening"]
    env.svc.reserve_mic("chatbox")
    assert not env.svc.mic_reserved()                              # the wake won: Connor hears the request
    env.svc.release_mic("chatbox")


# ------------------------------------------------------------------ restarts
async def test_a_device_refresh_brings_the_detector_back(env, monkeypatch):
    from connor.voice import service as vs
    monkeypatch.setattr(vs, "reinit_portaudio", lambda: True)
    monkeypatch.setattr(vs, "list_devices", lambda: {"inputs": [], "outputs": []})
    wake = await wake_on(env)
    first = wake.listener.detector
    r = await env.hub.handlers["voice.devices.refresh"]({}, None)
    assert r["refreshed"] and wake.detecting and wake.listener.detector is not first
    assert env.hub.state["wake"] == "waiting" and env.hub.state["wake_detector"] == "microwakeword"


async def test_switching_engine_keeps_the_detector(env):
    await wake_on(env)
    env.st.update({"stt": {"engine": "parakeet"}})
    await settle(30)
    assert env.svc.wake.running and env.svc.wake.detecting


async def test_leaving_wake_mode_stops_the_listener_and_the_thread(env):
    wake = await wake_on(env)
    lst = wake.listener
    await wake.stop()
    assert not wake.detecting and wake.listener is None
    assert not lst._thread.is_alive() and env.hub.state["wake"] == "off"


# ------------------------------------------------------------------ the cut itself
def seg_with(*probs):
    s = Segmenter(SegmenterConfig(endpoint_silence_ms=96, min_speech_ms=64, preroll_ms=96, start_ms=64))
    out = []
    for i, p in enumerate(probs):
        out += s.feed(np.full(WINDOW, float(i + 1), np.float32), p)
    return s, out


def test_cut_in_an_open_segment_keeps_only_the_tail():
    s, ev = seg_with(0, 1, 1, 1, 1, 1)
    assert s.active and ev[0].kind == "start"
    s.cut(64.0)
    assert [w[0] for w in s._buf] == [5.0, 6.0] and s.speech_ms == 0.0      # the tail is the wake word's
    closed = [e for i in range(4) for e in s.feed(np.zeros(WINDOW, np.float32), 0.0)]
    assert closed[-1].kind == "end" and closed[-1].segment.audio[0] == 5.0


def test_cut_with_no_segment_shrinks_the_pre_roll():
    s, _ = seg_with(0, 0, 0)
    s.cut(32.0)
    assert [w[0] for w in s._pre] == [3.0]
    s.feed(np.full(WINDOW, 9.0, np.float32), 1.0)
    ev = s.feed(np.full(WINDOW, 9.0, np.float32), 1.0)
    assert ev[0].kind == "start" and ev[0].preroll[0] == 3.0


def test_cut_in_a_candidate_run_keeps_it_short():
    s, _ = seg_with(0, 0, 1)
    s.cut(32.0)
    assert [w[0] for w in s._run] == [3.0] and not s._pre


def test_a_long_utterance_counts_from_the_cut():
    s = Segmenter(SegmenterConfig(max_utterance_s=1.0, start_ms=32))
    for _ in range(25):
        s.feed(np.ones(WINDOW, np.float32), 1.0)
    s.cut(32.0)
    assert not any(e.kind == "end" for _ in range(25) for e in s.feed(np.ones(WINDOW, np.float32), 1.0))


# ------------------------------------------------------------------ the real package
def test_the_real_detector_runs_and_stays_quiet_on_silence():
    """The DLL, the model file and the window size: not a measure of accuracy."""
    pytest.importorskip("pymicro_wakeword")
    d = wake_detector.WakeDetector(0.9)
    assert d._model.probability_cutoff == 0.9
    assert not any(d.feed(np.zeros(WINDOW, np.float32)) for _ in range(100))
    assert wake_detector.WakeDetector(5.0)._model.probability_cutoff == wake_detector.MAX_CUTOFF
    assert wake_detector.WakeDetector(0.0)._model.probability_cutoff == wake_detector.MIN_CUTOFF


def test_listener_feeds_every_window_to_the_detector(monkeypatch):
    monkeypatch.setattr(tuning, "MIN_SPEECH_MS", 64.0)
    det = FakeDetector()
    lst = ContinuousListener(types.SimpleNamespace(barge_in=False, barge_in_sensitivity=0.5,
                                                   endpoint_silence_ms=96), ListenerCallbacks(),
                             vad_factory=ScriptVad, detector=det)
    lst.start(open_mic=False)
    lst.feed(windows(QUIET, 7))
    lst.drain()
    lst.stop()
    assert len(det.heard) == 7 and all(len(w) == WINDOW for w in det.heard)
