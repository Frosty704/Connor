"""The live preview on Parakeet GPU: what starts a look, what's never looked at, what it costs, and that the engine's
lifecycle and the final don't notice it. Real listener, segmenter, gate and worker thread; fake VAD, detector, mic
and engine. Nothing here loads a model or starts a server."""
import asyncio
import json
import logging
import threading
import types

import numpy as np
import pytest

from connor import paths
from connor.config import SettingsStore
from connor.hub import Hub
from connor.voice import live_preview, parakeet_gpu as pg, parakeet_gpu_install as gi, parakeet_install as pi, tuning
from connor.voice import stt_parakeet_gpu as gpu
from connor.voice.audio import MicCapture
from connor.voice.continuous import ContinuousListener
from connor.voice.stt_parakeet_gpu import ParakeetGpuEngine, Unavailable
from connor.voice.stt_whisper import Transcript
from connor.voice.vad import WINDOW, Segmenter, SegmenterConfig
from test_wake_detector import PRIVATE, QUIET, SPEECH, FakeCore, FakeDetector, FakeMic, _with_script_vad, windows

SR = 16000
SECOND = int(SR / WINDOW) + 1           # windows in a little over a second: one tick due
BEFORE = 0.25                           # audio markers: a test can tell where a sample came from
AFTER = 0.5
SECRET = " ".join(PRIVATE)


class FakeGpu:
    """ParakeetGpuEngine's surface. `hold` keeps a look running until a test lets it go."""

    def __init__(self):
        self.ready = False
        self.loads = self.unloads = 0
        self.looks, self.calls, self.script = [], [], []
        self.look_text = "hello there"
        self.fail = None
        self.hold = None
        self.in_look = threading.Event()
        self.idle = 0.0

    def idle_s(self):
        return self.idle

    def load(self):
        self.loads += 1
        self.ready = True

    def unload(self):
        self.unloads += 1
        self.ready = False

    def transcribe(self, audio, *, private=False, words=False, speech_s=None):
        self.calls.append({"audio": np.array(audio, copy=True), "private": private})
        text = self.script.pop(0) if self.script else ""
        return Transcript(text, 5, 1.0, 1.0, "en", "cuda", "" if text else "empty")

    def preview(self, audio, *, private=False, speech_s=None):
        self.looks.append({"audio": np.array(audio, copy=True), "private": private, "speech_s": speech_s})
        self.in_look.set()
        if self.hold is not None:
            self.hold.wait(5)
        if self.fail:
            raise self.fail
        return self.look_text


@pytest.fixture
async def make(monkeypatch, tmp_path, caplog):
    from connor import secrets
    from connor.voice import azure_common
    from connor.voice import service as vs
    monkeypatch.setattr(secrets, "get", lambda name: None)
    monkeypatch.setattr(paths, "CACHE", tmp_path / "cache")
    monkeypatch.setattr(azure_common, "have_creds", lambda: False)
    monkeypatch.setattr(gi, "installed", lambda models=None, tools=None: True)
    monkeypatch.setattr(pi, "installed", lambda models=None: False)
    monkeypatch.setattr(ContinuousListener, "__init__", _with_script_vad(ContinuousListener.__init__))
    monkeypatch.setattr(tuning, "MIN_SPEECH_MS", 64.0)             # short test audio: blips under 64 ms, not 250
    FakeDetector.made = []
    caplog.set_level(logging.DEBUG)
    made = []

    async def build(preview=True, mode="hold", **stt):
        hub = Hub()
        hub.bind_loop(asyncio.get_running_loop())
        events: list = []
        hub.on_event(lambda t, d: events.append((t, json.loads(json.dumps(d, default=str)))))
        st = SettingsStore(tmp_path / "settings.json")
        st.update({"general": {"sound_effects": False},
                   "hotkeys": {"talk_mode": mode},
                   "stt": {"engine": "parakeet_gpu", "parakeet_gpu_preview": preview, "endpoint_silence_ms": 96, **stt}})
        svc = vs.create(FakeCore(hub, st))
        svc.hotkeys.start = lambda b: None
        svc.mic_factory = FakeMic
        svc.wake.detector_factory = FakeDetector
        fg = FakeGpu()
        svc.pgpu.make = lambda: fg
        whisper_loads: list = []
        svc._start_whisper_load = lambda: whisper_loads.append(1)    # Whisper is the fallback; no model here
        agent: list = []

        async def on_utt(text, meta):
            agent.append((text, meta))
        svc.on_utterance(on_utt)
        await svc.start()
        made.append(svc)
        env = types.SimpleNamespace(svc=svc, hub=hub, st=st, events=events, gpu=fg, agent=agent, caplog=caplog,
                                    whisper_loads=whisper_loads)
        await loaded(env)
        if mode == "wake":
            for _ in range(200):
                if svc.wake.running:
                    break
                await asyncio.sleep(0.01)
            await settle(3)
        return env

    yield build
    for svc in made:
        await svc.stop()


async def settle(n=15):
    for _ in range(n):
        await asyncio.sleep(0.01)


async def loaded(env):
    if env.svc.pgpu.task is not None:
        await asyncio.wait_for(asyncio.shield(env.svc.pgpu.task), 5)
    await settle(3)


async def feed(env, audio, lst=None):
    lst = lst or env.svc.wake.listener
    lst.feed(audio)
    await asyncio.to_thread(lst.drain)
    await settle()


def fire():
    FakeDetector.made[-1].fire = True


def partials(env):
    return [d["text"] for t, d in env.events if t == "stt.partial"]


def notices(env):
    return [d for t, d in env.events if t == "notify"]


def speech(seconds, marker=SPEECH):
    return windows(marker, int(seconds * SR / WINDOW))


END = windows(QUIET, 6)


async def armed_by_a_bare_wake_word(env):
    """Transcription detection: a bare wake word, then the window is open."""
    env.gpu.script = ["Connor"]
    await feed(env, np.concatenate([windows(SPEECH, 8), END]))
    await settle()
    assert env.svc.wake.gate.armed


# ------------------------------------------------------------------ the setting
def test_it_is_off_by_default_and_a_saved_file_without_it_stays_off(tmp_path):
    p = tmp_path / "settings.json"
    p.write_text(json.dumps({"stt": {"engine": "parakeet_gpu", "wake_word": "Nova"}}), encoding="utf-8")
    s = SettingsStore(p).s.stt
    assert s.parakeet_gpu_preview is False and "parakeet_gpu_preview_ms" not in type(s).model_fields     # 1000 ms, fixed
    assert tuning.PREVIEW_INTERVAL_MS == 1000.0
    assert (s.engine, s.wake_word) == ("parakeet_gpu", "Nova")


def test_a_saved_choice_survives_a_load(tmp_path):
    p = tmp_path / "settings.json"
    p.write_text(json.dumps({"stt": {"parakeet_gpu_preview": True, "parakeet_gpu_preview_ms": 2500}}), encoding="utf-8")
    s = SettingsStore(p).s.stt
    assert s.parakeet_gpu_preview is True and not p.with_suffix(".bad.json").exists()     # the interval was dropped, the choice stayed


async def test_turning_it_on_restarts_no_listening_and_wakes_no_server(make):
    env = await make(preview=False, mode="wake", wake_detector="microwakeword")
    lst = env.svc.wake.listener
    env.gpu.idle = pg.IDLE_UNLOAD_S + 1
    await env.svc.pgpu.tick()
    assert env.svc.pgpu.asleep
    env.st.update({"stt": {"parakeet_gpu_preview": True}})     # the store applies it by itself
    await settle()
    assert env.svc._last_stt["parakeet_gpu_preview"] is True   # it did
    assert env.svc.wake.listener is lst and env.gpu.loads == 1 and env.svc.pgpu.asleep


# ------------------------------------------------------------------ voice activation, microWakeWord
async def test_nothing_before_the_wake_is_looked_at_or_published(make):
    env = await make(mode="wake", wake_detector="microwakeword")
    await feed(env, speech(3.0, BEFORE))                       # talking, nobody woke Connor
    assert env.gpu.looks == [] and env.gpu.calls == [] and partials(env) == []
    await feed(env, END)
    assert env.gpu.looks == [] and env.gpu.calls == [] and partials(env) == []


async def test_speech_before_the_wake_in_one_breath_is_cut_from_every_look(make):
    env = await make(mode="wake", wake_detector="microwakeword")
    await feed(env, speech(3.0, BEFORE))
    assert env.gpu.looks == []
    fire()
    await feed(env, windows(BEFORE, 1))                        # the detector fires here, in the open segment
    await feed(env, speech(2.5, AFTER))
    assert env.gpu.looks and partials(env) == ["hello there"] * len(partials(env)) and partials(env)
    keep = {round(float(x), 3) for look in env.gpu.looks for x in np.unique(look["audio"])}
    assert keep <= {BEFORE, AFTER}
    for look in env.gpu.looks:                                 # only the listener's short tail of the wake itself
        assert np.count_nonzero(look["audio"] == BEFORE) <= 8 * WINDOW
        assert look["private"] is True


async def test_a_wake_with_the_request_after_a_pause(make):
    env = await make(mode="wake", wake_detector="microwakeword")
    fire()
    await feed(env, windows(QUIET, 3))
    await feed(env, speech(1.5, AFTER))
    assert len(env.gpu.looks) == 1 and partials(env) == ["hello there"]


async def test_the_wake_word_itself_does_not_show(make):
    env = await make(mode="wake", wake_detector="microwakeword")
    env.gpu.look_text = "Connor, what time"
    fire()
    await feed(env, windows(QUIET, 3))
    await feed(env, speech(1.5, AFTER))
    assert partials(env) == ["what time"]
    env.gpu.look_text = "Connor"
    await feed(env, speech(1.2, AFTER))
    assert partials(env) == ["what time"]                      # nothing after the name yet


async def test_the_final_is_the_whole_recording_and_a_preview_never_stands_in_for_it(make):
    env = await make(mode="wake", wake_detector="microwakeword")
    env.gpu.look_text = "a rough guess"
    env.gpu.script = ["what time is it"]
    fire()
    await feed(env, windows(QUIET, 3))
    await feed(env, speech(2.5, AFTER))
    await feed(env, END)
    await settle()
    assert [t for t, _ in env.agent] == ["what time is it"] and "a rough guess" in partials(env)
    assert len(env.gpu.calls) == 1 and env.gpu.calls[0]["private"] is True
    assert len(env.gpu.calls[0]["audio"]) > max(len(x["audio"]) for x in env.gpu.looks)


async def test_text_is_not_logged(make):
    env = await make(mode="wake", wake_detector="microwakeword")
    env.gpu.look_text = SECRET
    fire()
    await feed(env, windows(QUIET, 3))
    await feed(env, speech(1.5, AFTER))
    assert partials(env) == [SECRET] and PRIVATE[0] not in env.caplog.text


# ------------------------------------------------------------------ voice activation, transcription
async def test_a_one_breath_segment_is_unknown_so_it_gets_no_look(make):
    env = await make(mode="wake", wake_detector="transcription")
    env.gpu.script = ["Connor what time is it"]
    await feed(env, speech(3.0, BEFORE))
    assert env.gpu.looks == [] and partials(env) == []
    await feed(env, END)
    assert env.gpu.looks == [] and partials(env) == [] and [t for t, _ in env.agent] == ["what time is it"]


async def test_a_segment_that_began_in_the_window_gets_looks(make):
    env = await make(mode="wake", wake_detector="transcription")
    await armed_by_a_bare_wake_word(env)
    await feed(env, speech(1.5, AFTER))
    assert len(env.gpu.looks) == 1 and partials(env) == ["hello there"]


async def test_a_gate_closed_since_the_segment_began_stops_the_looks(make):
    env = await make(mode="wake", wake_detector="transcription")
    await armed_by_a_bare_wake_word(env)
    await feed(env, speech(0.5, AFTER))
    env.svc.wake.gate.reset()
    await feed(env, speech(2.0, AFTER))
    assert env.gpu.looks == [] and partials(env) == []


async def test_a_look_that_lands_on_a_closed_gate_is_dropped(make):
    env = await make(mode="wake", wake_detector="transcription")
    await armed_by_a_bare_wake_word(env)
    env.gpu.hold = threading.Event()
    await feed(env, speech(1.5, AFTER))
    env.svc.wake.gate.reset()
    env.gpu.hold.set()
    await settle()
    assert len(env.gpu.looks) == 1 and partials(env) == []


# ------------------------------------------------------------------ Connor's own voice
async def test_an_echo_of_connors_speech_does_not_show(make):
    env = await make(mode="wake", wake_detector="microwakeword")
    env.gpu.look_text = "the weather is fine today"
    env.svc.speech.recent_spoken = lambda s: ["The weather is fine today."]
    fire()
    await feed(env, windows(QUIET, 3))
    await feed(env, speech(1.5, AFTER))
    assert len(env.gpu.looks) == 1 and partials(env) == []


async def test_a_segment_over_connors_speech_is_not_even_looked_at(make):
    env = await make(mode="wake", wake_detector="transcription")
    await armed_by_a_bare_wake_word(env)
    env.svc.wake.listener.tts_speaking = lambda: True          # never a barge-in: it stays an overlap
    env.svc.wake.listener.barge_enabled = False
    await feed(env, speech(2.5, AFTER))
    assert env.gpu.looks == [] and partials(env) == []


async def test_echo_in_continuous_does_not_show_either(make):
    env = await make(mode="continuous")
    env.gpu.look_text = "the weather is fine today"
    env.svc.speech.recent_spoken = lambda s: ["The weather is fine today."]
    lst = await arm(env)
    await feed(env, speech(1.5, AFTER), lst)
    assert len(env.gpu.looks) == 1 and partials(env) == []


async def test_a_reserved_mic_is_not_looked_at(make):
    """Speech for something else, even the part recorded just before the mic went deaf."""
    env = await make()
    env.svc.preview.begin(lambda t: t)
    read = []
    env.svc.reserve_mic("chatbox")
    env.svc.preview.tick(5000, read.append)
    assert read == []
    env.svc.release_mic("chatbox")
    env.svc.preview.tick(5000, read.append)
    assert read == [live_preview.TAIL_S]                       # and the check above was what stopped it


# ------------------------------------------------------------------ continuous and push-to-talk
async def arm(env):
    env.svc.listen_start()
    for _ in range(200):
        if env.svc.listener is not None:
            break
        await asyncio.sleep(0.01)
    return env.svc.listener


async def test_continuous_shows_words_and_the_final_is_normal(make):
    env = await make(mode="continuous")
    env.gpu.script = ["what time is it"]
    lst = await arm(env)
    await feed(env, speech(1.5, AFTER), lst)
    assert partials(env) == ["hello there"] and env.gpu.looks[0]["private"] is True
    await feed(env, END, lst)
    await settle()
    assert [t for t, _ in env.agent] == ["what time is it"]


class FakePttMic(MicCapture):
    """MicCapture's bookkeeping with no device: a test pushes the audio through its callback."""

    def start(self):
        pass

    def stop(self):
        with self._lock:
            audio = np.concatenate(self._chunks) if self._chunks else np.zeros(0, np.float32)
            self._chunks = []
        return audio

    def say(self, audio):
        for i in range(0, len(audio), 320):
            self._callback(audio[i:i + 320, None], 320, None, None)


async def ptt(env, monkeypatch):
    from connor.voice import service as vs
    mics = []

    def mic(*a, **kw):
        mics.append(FakePttMic(*a, **kw))
        return mics[-1]
    monkeypatch.setattr(vs, "MicCapture", mic)
    env.svc._want_listen = True
    await env.svc._ptt_start_async()
    return mics[-1]


async def test_push_to_talk_shows_words_while_held(make, monkeypatch):
    env = await make()
    mic = await ptt(env, monkeypatch)
    env.gpu.script = ["what time is it"]
    await asyncio.to_thread(mic.say, np.full(int(1.5 * SR), 0.2, np.float32))
    await settle()
    assert len(env.gpu.looks) == 1 and partials(env) == ["hello there"]
    await env.svc._ptt_stop_async()
    await settle()
    assert [t for t, _ in env.agent] == ["what time is it"]
    assert len(env.gpu.calls[0]["audio"]) == int(1.5 * SR)


async def test_a_held_key_with_nobody_talking_decodes_nothing(make, monkeypatch):
    env = await make()
    mic = await ptt(env, monkeypatch)
    await asyncio.to_thread(mic.say, np.zeros(3 * SR, np.float32))
    await settle()
    assert env.gpu.looks == []


async def test_push_to_talk_with_it_off_streams_nothing(make, monkeypatch):
    env = await make(preview=False)
    mic = await ptt(env, monkeypatch)
    assert mic.on_chunk is None


def test_recent_is_the_newest_audio():
    mic = FakePttMic(max_seconds=60)
    assert len(mic.recent(1.0)) == 0
    mic.say(np.arange(32000, dtype=np.float32))
    got = mic.recent(0.5)
    assert len(got) == 8000 and got[-1] == 31999 and got[0] == 24000
    assert len(mic.recent(100)) == 32000


# ------------------------------------------------------------------ only where it was asked for
@pytest.mark.parametrize("engine", ["whisper", "parakeet", "azure", "webspeech"])
async def test_no_other_engine_gets_a_look(make, engine, monkeypatch):
    from connor.voice import azure_common, service as vs
    from test_parakeet import FakeParakeet
    # the named engine has to be able to run, or the service falls back to Whisper and that is what gets tested
    if engine == "parakeet":
        monkeypatch.setattr(pi, "installed", lambda models=None: True)
        monkeypatch.setattr(vs, "ParakeetEngine", lambda threads: FakeParakeet())
    elif engine == "azure":
        monkeypatch.setattr(azure_common, "have_creds", lambda: True)
    elif engine == "webspeech":
        monkeypatch.setattr(vs.VoiceService, "_webspeech_installed", lambda self: True)
        monkeypatch.setattr(vs.VoiceService, "_webspeech_warmup", lambda self: None)    # it starts a browser
    env = await make(engine=engine)
    assert env.svc._effective_engine() == engine
    assert env.svc.preview.wanted() is False
    env.svc.preview.begin(lambda t: t)
    calls = []
    env.svc.preview.tick(5000, lambda s: calls.append(s))
    await settle(3)
    assert calls == [] and env.gpu.looks == []


async def test_english_only_means_a_look_only_in_english(make):
    env = await make(language="ja")
    assert env.svc.preview.wanted() is False


async def test_the_setting_off_is_nothing_at_all(make):
    env = await make(preview=False, mode="wake", wake_detector="microwakeword")
    fire()
    await feed(env, windows(QUIET, 3))
    await feed(env, speech(2.5, AFTER))
    assert env.gpu.looks == [] and partials(env) == []


async def test_turning_it_off_stops_it_mid_sentence(make):
    env = await make(mode="wake", wake_detector="microwakeword")
    fire()
    await feed(env, windows(QUIET, 3))
    await feed(env, speech(1.5, AFTER))
    assert len(env.gpu.looks) == 1
    env.st.update({"stt": {"parakeet_gpu_preview": False}})
    await feed(env, speech(2.5, AFTER))
    assert len(env.gpu.looks) == 1


@pytest.mark.parametrize("one_breath", [False, True])
async def test_azure_for_the_request_brings_its_own_partials(make, monkeypatch, one_breath):
    from connor.voice import azure_common, stt_azure
    from test_parakeet import FakeAzure
    monkeypatch.setattr(azure_common, "have_creds", lambda: True)
    monkeypatch.setattr(stt_azure, "AzureSTTSession", FakeAzure)
    FakeAzure.made = []
    env = await make(mode="wake", wake_detector="microwakeword", wake_prompt_engine="azure")
    await feed(env, speech(0.3, BEFORE) if one_breath else windows(QUIET, 3))
    fire()
    await feed(env, windows(BEFORE if one_breath else QUIET, 1))
    await feed(env, speech(2.5, AFTER))
    assert env.gpu.looks == []


# ------------------------------------------------------------------ what it costs
async def test_about_once_a_second(make):
    env = await make(mode="wake", wake_detector="microwakeword")
    fire()
    await feed(env, windows(QUIET, 3))
    for _ in range(4):
        await feed(env, speech(1.05, AFTER))
    assert 3 <= len(env.gpu.looks) <= 4


async def test_the_interval_is_fixed_and_cant_be_set_to_nothing(make, monkeypatch):
    monkeypatch.setattr(tuning, "PREVIEW_INTERVAL_MS", 3000.0)
    env = await make(mode="wake", wake_detector="microwakeword")
    fire()
    await feed(env, windows(QUIET, 3))
    await feed(env, speech(2.5, AFTER))
    assert env.gpu.looks == []
    await feed(env, speech(1.0, AFTER))
    assert len(env.gpu.looks) == 1
    monkeypatch.setattr(tuning, "PREVIEW_INTERVAL_MS", 0.0)
    env.svc.preview.begin(lambda t: t)
    assert env.svc.preview._every_ms == live_preview.MIN_INTERVAL_MS


async def test_only_the_newest_12_s_is_decoded(make):
    env = await make(mode="wake", wake_detector="microwakeword")
    fire()
    await feed(env, windows(QUIET, 3))
    await feed(env, speech(20.0, AFTER))
    assert env.gpu.looks
    limit = live_preview.TAIL_S * SR
    assert max(len(x["audio"]) for x in env.gpu.looks) <= limit and len(env.gpu.looks[-1]["audio"]) > limit - WINDOW


async def test_a_tick_during_a_look_is_skipped_never_queued(make):
    env = await make(mode="wake", wake_detector="microwakeword")
    env.gpu.hold = threading.Event()
    fire()
    await feed(env, windows(QUIET, 3))
    await feed(env, speech(4.5, AFTER))
    assert len(env.gpu.looks) == 1
    env.gpu.hold.set()
    await settle()
    assert len(env.gpu.looks) == 1 and partials(env) == ["hello there"]
    await feed(env, speech(1.2, AFTER))
    assert len(env.gpu.looks) == 2


async def test_no_new_speech_means_no_look(make):
    env = await make(mode="continuous", endpoint_silence_ms=5000)
    lst = await arm(env)
    await feed(env, speech(1.5, AFTER), lst)
    assert len(env.gpu.looks) == 1
    await feed(env, windows(QUIET, SECOND), lst)               # one more, for the words since the last look
    assert len(env.gpu.looks) == 2
    await feed(env, windows(QUIET, 3 * SECOND), lst)           # still inside the segment, nobody talking
    assert len(env.gpu.looks) == 2


async def test_it_starts_nothing_on_a_timer(make):
    env = await make(mode="wake", wake_detector="microwakeword")
    before = set(env.svc._tasks)
    await feed(env, windows(QUIET, 3 * SECOND))
    await settle()
    assert env.gpu.looks == [] and set(env.svc._tasks) <= before


# ------------------------------------------------------------------ the end of a segment
async def test_a_look_that_lands_after_the_segment_ended_is_dropped(make):
    env = await make(mode="wake", wake_detector="microwakeword")
    env.gpu.script = ["what time is it"]
    env.gpu.hold = threading.Event()
    fire()
    await feed(env, windows(QUIET, 3))
    await feed(env, speech(1.5, AFTER))
    assert env.gpu.in_look.is_set() and len(env.gpu.looks) == 1
    await feed(env, END)
    await settle()
    assert [t for t, _ in env.agent] == ["what time is it"]    # the final didn't wait for this fake's look
    env.gpu.hold.set()
    await settle()
    assert partials(env) == []


async def test_a_look_that_waited_for_a_thread_doesnt_run_for_an_ended_segment(make):
    env = await make()
    env.svc.preview.begin(lambda t: t)
    seg = env.svc.preview._seg
    env.svc.preview.end()
    assert env.svc.preview._look(seg, np.zeros(SR, np.float32), 1.0) is None and env.gpu.looks == []


async def test_a_listener_stopped_mid_sentence_ends_it(make):
    env = await make(mode="continuous")
    env.gpu.hold = threading.Event()
    lst = await arm(env)
    await feed(env, speech(1.5, AFTER), lst)
    env.svc.listen_stop()
    for _ in range(200):
        if env.svc.listener is None:
            break
        await asyncio.sleep(0.01)
    env.gpu.hold.set()
    await settle()
    assert len(env.gpu.looks) == 1 and partials(env) == []


# ------------------------------------------------------------------ a failure
async def test_a_failed_look_ends_the_previews_of_that_segment_quietly(make):
    env = await make(mode="wake", wake_detector="microwakeword")
    env.gpu.fail = Unavailable("no answer")
    env.gpu.script = ["what time is it"]
    fire()
    await feed(env, windows(QUIET, 3))
    await feed(env, speech(1.5, AFTER))
    assert len(env.gpu.looks) == 1
    await feed(env, speech(3.0, AFTER))
    assert len(env.gpu.looks) == 1                             # no second try on this segment
    await feed(env, END)
    await settle()
    assert [t for t, _ in env.agent] == ["what time is it"] and partials(env) == [] and notices(env) == []
    assert env.svc.pgpu.error == "" and env.svc.pgpu.loaded and env.svc._effective_engine() == "parakeet_gpu"
    assert env.gpu.unloads == 0


async def test_the_next_segment_tries_again(make):
    env = await make(mode="wake", wake_detector="microwakeword")
    env.gpu.fail = Unavailable("no answer")
    env.gpu.script = ["what time is it"]
    fire()
    await feed(env, windows(QUIET, 3))
    await feed(env, speech(1.5, AFTER))
    await feed(env, END)
    await settle()
    env.gpu.fail = None
    fire()
    await feed(env, windows(QUIET, 3))
    await feed(env, speech(1.5, AFTER))
    assert partials(env) == ["hello there"]


# ------------------------------------------------------------------ the engine's lifecycle
async def test_an_asleep_engine_stays_asleep(make):
    env = await make(mode="wake", wake_detector="microwakeword")
    env.gpu.idle = pg.IDLE_UNLOAD_S + 1
    await env.svc.pgpu.tick()
    assert env.svc.pgpu.asleep
    fire()
    await feed(env, windows(QUIET, 3))
    await feed(env, speech(2.5, AFTER))
    assert env.gpu.looks == [] and env.gpu.loads == 1 and env.svc.pgpu.asleep
    await env.svc._update_ready()
    assert env.hub.state["stt_ready"] is True


async def test_an_engine_that_failed_gets_no_look_and_the_fallback_is_the_same(make):
    env = await make(mode="wake", wake_detector="microwakeword")
    await env.svc.pgpu.failed("gone")
    await settle()
    assert env.svc._effective_engine() == "whisper" and env.whisper_loads
    assert env.svc.preview.wanted() is False and env.svc.pgpu.peek(np.zeros(SR, np.float32)) is None


class Server:
    def __init__(self, exe=None, model=None):
        self.alive, self.calls, self.fail, self.starts = True, [], None, 0

    def start(self, cancelled):
        self.starts += 1

    def stop(self):
        self.alive = False

    def transcribe(self, audio, words, timeout=gpu.REQUEST_TIMEOUT_S):
        self.calls.append(timeout)
        if self.fail:
            raise self.fail
        return {"text": " some words "}


def engine():
    made = []

    def server(exe, model):
        made.append(Server())
        return made[-1]
    e = ParakeetGpuEngine("exe", "model", make_server=server)
    e.load()
    return e, made


AUDIO = np.full(SR, 0.1, np.float32)


def test_a_look_gets_the_text_with_a_short_timeout():
    e, made = engine()
    assert e.preview(AUDIO) == "some words" and made[0].calls == [gpu.PREVIEW_TIMEOUT_S]
    assert gpu.PREVIEW_TIMEOUT_S < gpu.REQUEST_TIMEOUT_S


def test_a_look_doesnt_count_as_use():
    e, made = engine()
    e._last_used = 123.0
    e.preview(AUDIO)
    assert e._last_used == 123.0


def test_a_look_never_starts_or_replaces_a_server():
    e, made = engine()
    made[0].fail = Unavailable("no answer")
    with pytest.raises(Unavailable):
        e.preview(AUDIO)
    assert len(made) == 1 and e._srv is made[0] and made[0].alive and len(made[0].calls) == 1  # and no second try
    made[0].alive = False
    assert e.preview(AUDIO) is None and len(made) == 1
    e._srv = None
    assert e.preview(AUDIO) is None and len(made) == 1


def test_a_look_gives_way_to_a_decode():
    e, made = engine()

    class Taken:
        asked: list = []

        def acquire(self, *a, **kw):
            self.asked.append((a, kw))
            return False
    with e._lock:
        assert e.preview(AUDIO) is None
    assert made[0].calls == [] and not e._lock.locked()
    e._lock = Taken()
    assert e.preview(AUDIO) is None and Taken.asked == [((), {"blocking": False})]     # it doesn't wait at all


def test_a_final_waits_for_at_most_the_look_in_flight():
    e, made = engine()
    inside, go, done = threading.Event(), threading.Event(), threading.Event()
    real = made[0].transcribe

    def slow(audio, words, timeout=gpu.REQUEST_TIMEOUT_S):
        inside.set()
        go.wait(5)
        return real(audio, words, timeout)
    made[0].transcribe = slow
    look = threading.Thread(target=e.preview, args=(AUDIO,), daemon=True)
    look.start()
    assert inside.wait(5)
    made[0].transcribe = real

    def final():
        e.transcribe(AUDIO)
        done.set()
    threading.Thread(target=final, daemon=True).start()
    assert not done.wait(0.05)                                 # behind the look in flight
    go.set()
    assert done.wait(5)
    look.join(5)
    assert made[0].calls == [gpu.PREVIEW_TIMEOUT_S, gpu.REQUEST_TIMEOUT_S]


def test_a_look_at_too_little_audio_isnt_sent():
    e, made = engine()
    assert e.preview(np.zeros(100, np.float32)) is None
    assert e.preview(AUDIO, speech_s=0.01) is None and made[0].calls == []


def test_recent_audio_is_a_tail_of_the_open_segment():
    s = Segmenter(SegmenterConfig())
    assert s.recent_audio(1.0) is None
    for i in range(10):
        s.feed(np.full(WINDOW, float(i), np.float32), 0.9)
    got = s.recent_audio(WINDOW * 2 / SR)
    assert len(got) == 2 * WINDOW and got[-1] == 9.0 and got[0] == 8.0
