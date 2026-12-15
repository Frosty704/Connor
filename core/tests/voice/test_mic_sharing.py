"""What a feature other than Connor uses from the voice service: extra hotkeys, the mic reservation,
ending a segment by hand, and Azure translation of one utterance."""
from __future__ import annotations

import asyncio
import json
import types

import azure.cognitiveservices.speech as speechsdk
import numpy as np
import pytest

from connor import paths
from connor.config import SettingsStore
from connor.hub import Hub
from connor.voice import azure_common, azure_translate
from connor.voice.continuous import ContinuousListener, ListenerCallbacks
from connor.voice.vad import WINDOW, Segmenter, SegmenterConfig
from connor.voice.wake_gate import WakeGate

SR = 16000


class FakeCore:
    def __init__(self, hub_, st):
        self.hub, self.settings, self.http = hub_, st, None
        self.services, self.service_errors = {}, {}


@pytest.fixture
async def svc(monkeypatch, tmp_path):
    from connor import secrets
    from connor.voice import service as vs
    monkeypatch.setattr(secrets, "get", lambda name: None)
    monkeypatch.setattr(paths, "CACHE", tmp_path / "cache")
    hub = Hub()
    hub.bind_loop(asyncio.get_running_loop())
    st = SettingsStore(tmp_path / "settings.json")
    s = vs.create(FakeCore(hub, st))
    s.pressed = []
    s.talk_pressed = lambda: s.pressed.append("talk")
    s.talk_released = lambda: None
    return s


# ------------------------------------------------------------------ hotkeys
async def test_extra_hotkey_runs_on_the_loop_with_press_and_release(svc):
    seen = []
    assert svc.set_hotkey("m.key", "f9", seen.append) == ""
    assert "m.key" in svc.hotkeys.matcher.bindings
    svc._on_hotkey("m.key", "press")
    svc._on_hotkey("m.key", "release")
    await asyncio.sleep(0)
    assert seen == [True, False] and svc.pressed == []


async def test_extra_hotkey_cannot_take_connors_keys(svc):
    seen = []
    why = svc.set_hotkey("m.key", "Shift+Ctrl+Space", seen.append)
    assert "talk key" in why and "m.key" not in svc.hotkeys.matcher.bindings
    assert svc.hotkeys.matcher.bindings["talk"].text == "ctrl+shift+space"
    svc._on_hotkey("talk", "press")
    await asyncio.sleep(0)
    assert seen == [] and svc.pressed == ["talk"]
    assert svc.set_hotkey("m.key", "f9", seen.append) == "" and svc.hotkey_problem("m.key") == ""


async def test_connor_moving_onto_the_keys_shows_as_a_clash(svc):
    svc.set_hotkey("m.key", "f9", lambda p: None)
    svc.s.hotkeys.talk = "f9"
    svc.hotkeys.set_bindings(svc._hotkey_bindings())
    assert "talk key" in svc.hotkey_problem("m.key") and svc.hotkeys.matcher.bindings["talk"].text == "f9"


async def test_empty_combo_and_removal(svc):
    svc.set_hotkey("m.key", "f9", lambda p: None)
    svc.set_hotkey("m.key", "", lambda p: None)
    assert "m.key" not in svc.hotkeys.matcher.bindings
    svc.remove_hotkey("m.key")
    assert "m.key" not in svc._extra_hotkeys


async def test_bad_keys_are_reported(svc):
    assert svc.set_hotkey("m.key", "notakey", lambda p: None)


# ------------------------------------------------------------------ the mic reservation
async def test_reservation_gives_way_while_connor_listens(svc):
    assert not svc.mic_reserved()
    svc.reserve_mic("x")
    assert svc.mic_reserved()
    await svc.hub.set_state(listening=True)
    assert not svc.mic_reserved()
    await svc.hub.set_state(listening=False)
    svc.release_mic("x")
    assert not svc.mic_reserved()


async def test_the_barge_in_monitor_is_deaf_while_reserved_but_an_armed_session_is_not(svc):
    svc.mic_factory = lambda feed: types.SimpleNamespace(start=lambda: None, stop=lambda: None)
    svc.reserve_mic("x")
    monitor = svc._make_listener("monitor")
    armed = svc._make_listener("armed")
    assert monitor.deaf() is True and armed.deaf() is False


async def test_voice_activation_listener_is_deaf_while_reserved(svc):
    svc.mic_factory = lambda feed: types.SimpleNamespace(start=lambda: None, stop=lambda: None)
    svc.reserve_mic("x")
    assert svc.wake._make_listener().deaf() is True


async def test_streaming_wake_engine_results_are_dropped_while_reserved(svc):
    fed = []

    async def ingest(text, final, engine):
        fed.append(text)
    svc.wake.running, svc.wake.ingest = True, ingest
    svc.reserve_mic("x")
    await svc.ingest_transcript("something for the chatbox", True, "webspeech")
    assert fed == []
    svc.release_mic("x")
    await svc.ingest_transcript("something for connor", True, "webspeech")
    assert fed == ["something for connor"]
    svc.wake.running = False


async def test_silent_notify_plays_nothing(svc):
    played = []
    svc.play_earcon = played.append
    await svc._on_hub_event("notify", {"level": "warn", "silent": True})
    assert played == []
    await svc._on_hub_event("notify", {"level": "warn"})
    assert played == ["notification"]


# ------------------------------------------------------------------ segments
class Vad:
    def prob(self, w):
        return 1.0 if float(np.abs(w).mean()) > 0.01 else 0.0


def stt(**kw):
    return types.SimpleNamespace(barge_in=True, barge_in_sensitivity=0.5, min_speech_ms=100, continuous_idle_off_s=0,
                                 endpoint_silence_ms=kw.get("endpoint", 300), max_utterance_s=60)


def listener(cbs, **kw):
    return ContinuousListener(stt(**kw.pop("tuning", {})), cbs, vad_factory=Vad, **kw)


def test_segmenter_flush_closes_the_open_segment():
    seg = Segmenter(SegmenterConfig(endpoint_silence_ms=10_000))
    assert seg.flush() is None
    w = np.full(WINDOW, 0.2, np.float32)
    for _ in range(20):
        seg.feed(w, 1.0)
    for _ in range(40):
        seg.feed(np.zeros(WINDOW, np.float32), 0.0)
    out = seg.flush()
    assert out is not None and not seg.active and out.speech_ms > 500
    assert len(out.audio) < 45 * WINDOW                  # the long quiet tail isn't kept
    assert seg.flush() is None


def test_stop_with_flush_ends_the_segment_after_the_queued_audio():
    got = []
    lst = listener(ListenerCallbacks(on_utterance=got.append), tuning={"endpoint": 60_000})
    lst.start(open_mic=False)
    lst.feed(np.full(SR, 0.2, np.float32))
    lst.stop(flush=True)
    assert len(got) == 1 and got[0].segment.speech_ms > 900


def test_stop_without_flush_drops_the_segment():
    got = []
    lst = listener(ListenerCallbacks(on_utterance=got.append), tuning={"endpoint": 60_000})
    lst.start(open_mic=False)
    lst.feed(np.full(SR, 0.2, np.float32))
    lst.drain()
    lst.stop()
    assert got == []


def test_a_deaf_listener_hears_no_speech_and_barges_in_on_nobody():
    barged, opened = [], []
    lst = listener(ListenerCallbacks(on_barge_in=lambda: barged.append(1), on_segment_start=lambda p, o: opened.append(1)),
                   tts_speaking=lambda: True, deaf=lambda: True)
    lst.start(open_mic=False)
    lst.feed(np.full(2 * SR, 0.2, np.float32))
    lst.drain()
    lst.stop()
    assert barged == [] and opened == []


def test_a_listener_that_is_not_deaf_does_hear_it():
    opened = []
    lst = listener(ListenerCallbacks(on_segment_start=lambda p, o: opened.append(1)))
    lst.start(open_mic=False)
    lst.feed(np.full(SR, 0.2, np.float32))
    lst.drain()
    lst.stop()
    assert opened == [1]


# ------------------------------------------------------------------ the gate
def test_anchored_gate_needs_the_word_first():
    g = WakeGate("chatbox", anchored=True)
    assert g.feed("look at the chatbox over there") is None and not g.armed
    assert g.feed("chatbox, hello").text == "hello"
    assert g.feed("well chatbox") is None and not g.armed
    assert g.feed("chatbox").kind == "wake" and g.armed


def test_unanchored_gate_keeps_its_behaviour():
    assert WakeGate("chatbox").feed("look at the chatbox over there").text == "over there"


# ------------------------------------------------------------------ Azure translation of one utterance
class Signal:
    def __init__(self):
        self.fns = []

    def connect(self, fn):
        self.fns.append(fn)

    def fire(self, evt):
        for fn in self.fns:
            fn(evt)


class FakeRecognizer:
    last = None

    def __init__(self, translation_config=None, audio_config=None, **kw):
        self.cfg = translation_config
        self.recognized, self.canceled, self.session_stopped = Signal(), Signal(), Signal()
        FakeRecognizer.last = self

    def start_continuous_recognition_async(self):
        return types.SimpleNamespace(get=lambda: None)

    def stop_continuous_recognition_async(self):
        return types.SimpleNamespace(get=lambda: None)


class FakeTranslationConfig:
    def __init__(self, **kw):
        self.kw, self.targets, self.profanity = kw, [], None
        self.speech_recognition_language = ""

    def add_target_language(self, t):
        self.targets.append(t)

    def set_profanity(self, p):
        self.profanity = p

    def set_property(self, *a):
        pass


@pytest.fixture
def azure(monkeypatch):
    monkeypatch.setattr(azure_common, "creds", lambda: ("k", "westus"))
    monkeypatch.setattr(speechsdk.translation, "SpeechTranslationConfig", FakeTranslationConfig)
    monkeypatch.setattr(speechsdk.translation, "TranslationRecognizer", FakeRecognizer)


def translated(text, out, tgt="ja"):
    return types.SimpleNamespace(result=types.SimpleNamespace(text=text, translations={tgt: out},
                                                              reason=speechsdk.ResultReason.TranslatedSpeech))


def test_azure_session_collects_what_was_said_and_its_translation(azure):
    s = azure_translate.AzureTranslationSession("en-US", "ja", profanity="removed")
    s.push(np.zeros(1600, np.float32))
    s.start()
    rec = FakeRecognizer.last
    assert rec.cfg.targets == ["ja"] and rec.cfg.speech_recognition_language == "en-US"
    assert rec.cfg.profanity == speechsdk.ProfanityOption.Removed
    rec.recognized.fire(translated("hello", "こんにちは"))
    rec.recognized.fire(translated("friend", "友達"))
    rec.session_stopped.fire(None)
    assert s.finish(timeout=1) == "hello friend" and s.translation == "こんにちは 友達"
    assert s.seconds_pushed == pytest.approx(0.1)


def test_azure_session_reports_a_cancel(azure, monkeypatch):
    s = azure_translate.AzureTranslationSession("en-US", "ja")
    s.start()
    det = types.SimpleNamespace(reason=speechsdk.CancellationReason.Error, error_code=None, error_details="denied 401")
    FakeRecognizer.last.canceled.fire(types.SimpleNamespace(cancellation_details=det))
    assert s.finish(timeout=1) == "" and "authentication" in s.error


def test_azure_session_without_a_key_says_so(monkeypatch):
    monkeypatch.setattr(azure_common, "creds", lambda: None)
    with pytest.raises(RuntimeError, match="key"):
        azure_translate.translation_recognizer("en-US", "ja")


@pytest.mark.parametrize("value, code", [("ja", "ja"), ("zh", "zh-Hans"), ("zh-TW", "zh-Hant"), ("pt-pt", "pt-pt"), ("en-US", "en"), ("", "en")])
def test_target_code(value, code):
    assert azure_translate.target_code(value) == code


def test_interpreter_uses_the_shared_recognizer():
    from connor.modules.live_translation import interpreter
    assert interpreter.translation_recognizer is azure_translate.translation_recognizer
    assert json.dumps(azure_translate.AUTO_CANDIDATES)
