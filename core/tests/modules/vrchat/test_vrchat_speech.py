"""Speech to the chatbox: modes, engines, translation, the tag, the wake gate, sharing the mic with
Connor, the order of chatbox output, and stopping. Real listener, segmenter and worker thread; fake
mic, VAD, recognizers and translators. Nothing here opens a device or loads a model."""
from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
import types
from pathlib import Path

import numpy as np
import pytest

from connor.config import SettingsStore
from connor.hub import Hub
from connor.modules.vrchat import speech as speech_mod
from connor.modules.vrchat.chatbox import MAX_CHARS, chatbox_windows, lang_tag, translation_tag, vlen
from connor.modules.vrchat.osc import chatbox_typing
from connor.modules.vrchat.service import VRChatService
from connor.modules.vrchat.speech import make_plan
from connor.translate.base import Support, Translation, TranslatorError
from connor.voice import earcons
from connor.voice.gated import GatedSpeech
from connor.voice.vad import WINDOW

from test_vrchat_service import FakeClock, RecordingSender

SR = 16000
PRIVATE = "my private conversation"


class FakeMic:
    def __init__(self, feed) -> None:
        self.feed, self.started, self.stopped = feed, False, False

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True


class BrokenMic(FakeMic):
    def start(self):
        raise OSError("no device")


class FakeVad:
    def prob(self, w):
        return 1.0 if float(np.abs(w).mean()) > 0.01 else 0.0


class FakeSTT:
    id = "whisper"

    def __init__(self) -> None:
        self.script: list[str] = []
        self.calls: list[dict] = []
        self.why = ""
        self.loads = self.closes = 0
        self.gate = threading.Event()
        self.gate.set()

    def ready(self):
        return (not self.why, self.why)

    def load(self):
        self.gate.wait(5)
        self.loads += 1

    def transcribe(self, audio, *, language=None, languages=None, speech_s=None):
        self.calls.append({"language": language, "languages": languages, "speech_s": speech_s, "n": len(audio)})
        return types.SimpleNamespace(text=self.script.pop(0) if self.script else "")

    def close(self):
        self.closes += 1


class FakeLease:
    id = "fake"

    def __init__(self, svc, engine) -> None:
        self.svc, self.engine = svc, engine

    def ready(self):
        return self.svc.ready(self.engine)

    def load(self):
        self.svc.loaded.append(self.engine)

    def translate(self, text, src, tgt, glossary=None):
        self.svc.calls.append((text, src, tgt, self.engine))
        if self.svc.error:
            raise TranslatorError(self.svc.error)
        if self.svc.dropped:
            return Translation("", 1, self.engine, self.svc.dropped)
        return Translation(self.svc.out or f"<{text}>", 1, self.engine)

    def close(self):
        self.svc.closed.append(self.engine)


class FakeTranslate:
    def __init__(self) -> None:
        self.why = self.no_pair = ""
        self.out = self.error = self.dropped = ""
        self.calls: list = []
        self.loaded: list = []
        self.closed: list = []

    def ready(self, engine):
        return (not self.why, self.why)

    def supports(self, engine, src, tgt):
        return Support(not self.no_pair, self.no_pair)

    def lease(self, engine):
        return FakeLease(self, engine)


class FakeStream:
    def __init__(self, voice, language, to_lang=None) -> None:
        self.voice, self.language, self.to_lang = voice, language, to_lang
        self.pushed = 0
        self.error = None
        self.seconds_pushed = 1.5
        self.aborted = False

    def push(self, a):
        self.pushed += len(a)

    def start(self):
        pass

    def finish(self):
        return self.voice.stream_text

    def abort(self):
        self.aborted = True

    @property
    def translation(self):
        return self.voice.stream_translation


class FakeVoice:
    wake = None

    def __init__(self) -> None:
        self.is_speaking = False
        self.player = types.SimpleNamespace(busy=False, output_level=lambda lookback: 0.0)
        self.spoken: list[str] = []
        self.speech = types.SimpleNamespace(recent_spoken=lambda s: self.spoken)
        self.sounds: list[str] = []
        self.reserved: set[str] = set()
        self.streams: list[FakeStream] = []
        self.stream_text = "from the stream"
        self.stream_translation = ""
        self.stream_why = ""
        self.usage: list[float] = []
        self.keys_problem = ""
        self.parakeet_why = ""
        self.parakeet_gpu_why = ""

    def parakeet_ready(self):
        return (not self.parakeet_why, self.parakeet_why)

    def parakeet_gpu_ready(self):
        return (not self.parakeet_gpu_why, self.parakeet_gpu_why)

    sounds_on = staticmethod(lambda: True)

    def play_earcon(self, kind):
        if self.sounds_on():                  # as VoiceService.play_earcon does: the one Sounds switch
            self.sounds.append(kind)

    def reserve_mic(self, owner):
        self.reserved.add(owner)

    def release_mic(self, owner):
        self.reserved.discard(owner)

    def post_correct(self, text):
        return text

    def stream_ready(self, engine):
        return (not self.stream_why, self.stream_why)

    def open_stream(self, engine, language, on_partial=None):
        self.streams.append(FakeStream(self, language))
        return self.streams[-1]

    def open_translation_stream(self, language, to_lang):
        self.streams.append(FakeStream(self, language, to_lang))
        return self.streams[-1]

    def record_stream_seconds(self, seconds, what="other"):
        self.usage.append(seconds)

    def hotkey_problem(self, name):
        return self.keys_problem

    # what talking to Connor would call: none of it may run
    def say(self, *a):
        raise AssertionError("the chatbox must not speak")

    def on_utterance(self, *a):
        raise AssertionError("the chatbox must not reach the agent")


class Env:
    def __init__(self, tmp_path: Path, mic=FakeMic, **vrchat) -> None:
        self.core = types.SimpleNamespace(hub=Hub(), services={})
        self.hub = self.core.hub
        self.hub.bind_loop(asyncio.get_running_loop())
        self.core.settings = SettingsStore(path=tmp_path / "settings.json")
        pause = vrchat.pop("speech_pause_ms", None)          # what ends a message is the Voice tab's Silence to end now
        if pause is not None:
            self.core.settings.update({"stt": {"endpoint_silence_ms": pause}})
        self.set(speech_enabled=True, **vrchat)
        self.voice = FakeVoice()
        self.voice.sounds_on = lambda: self.core.settings.s.general.sound_effects
        self.tr = FakeTranslate()
        self.core.services.update(voice=self.voice, translate=self.tr)
        self.stt = FakeSTT()
        self.clock = FakeClock()
        self.sender = RecordingSender(self.clock)
        self.events: list = []
        self.hub.on_event(lambda t, d: self.events.append((t, json.loads(json.dumps(d, default=str)))))
        self.mics: list = []
        self.opened: list = []

        def make_mic(feed):
            self.mics.append(mic(feed))
            return self.mics[-1]
        self.svc = VRChatService(self.core, sender=self.sender, clock=self.clock, sleep=self.clock.sleep,
                                 mic_factory=make_mic, make_stt=self._make_stt, vad_factory=FakeVad)
        self.speech = self.svc.speech

    def _make_stt(self, core, *, engine="", language=""):
        self.opened.append((engine, language))
        return self.stt

    def set(self, **vrchat) -> None:
        self.core.settings.update({"modules": {"vrchat": vrchat}})

    async def until(self, pred, timeout=3.0):
        t0 = time.monotonic()
        while time.monotonic() - t0 < timeout:
            if pred():
                await asyncio.sleep(0)
                return True
            await asyncio.sleep(0.005)
        raise AssertionError("timed out")

    async def press(self, down=True, wait=True):
        self.speech.pressed(down)
        if wait:
            await self.settled()

    async def settled(self):
        for _ in range(4):
            while self.speech._tasks:
                await asyncio.gather(*list(self.speech._tasks), return_exceptions=True)
            await asyncio.sleep(0)

    def mic(self) -> FakeMic:
        return self.mics[-1]

    async def drain(self):
        lst = self.speech._session.listener
        await asyncio.to_thread(lst.drain)
        await asyncio.sleep(0)

    async def say(self, seconds=0.6, tail=0.0):
        """Speech on the mic, then quiet."""
        self.mic().feed(np.full(int(seconds * SR), 0.2, np.float32))
        if tail:
            self.mic().feed(np.zeros(int(tail * SR), np.float32))
        await self.drain()

    async def sent(self, n=1):
        await self.until(lambda: len(self.sender.chat_texts()) >= n)
        return self.sender.chat_texts()

    def pending_done(self):
        return self.speech._pending == 0 and not self.svc._own and not (self.svc._ojob and not self.svc._ojob.done())

    def types(self) -> set[str]:
        return {t for t, _ in self.events}


@pytest.fixture
async def make(tmp_path):
    envs: list[Env] = []

    async def build(mic=FakeMic, **vrchat) -> Env:
        env = Env(tmp_path, mic, **vrchat)
        envs.append(env)
        await env.svc.start()
        return env
    yield build
    for env in envs:
        await env.svc.stop()


# ------------------------------------------------------------------ the message
def test_tag_uses_the_owners_codes():
    assert translation_tag("en", "ja") == "[EN->JP]"
    assert translation_tag("ko", "zh") == "[KR->CN]"
    assert lang_tag("zh-Hans") == "CN" and lang_tag("ja-JP") == "JP" and lang_tag("es") == "ES"
    assert lang_tag("pt-BR") == "PT"


def test_tag_on_every_window_within_the_limit():
    text = " ".join(f"word{i}" for i in range(120))
    windows = chatbox_windows(text, MAX_CHARS, suffix=" [EN->JP]")
    assert len(windows) > 2
    assert all(w.endswith(" [EN->JP]") and vlen(w) <= MAX_CHARS for w in windows)
    assert " ".join(w[:-len(" [EN->JP]")] for w in windows).split()[-1] == "word119"


def test_tag_counts_utf16_units_and_long_cjk_stays_whole():
    text = "\U0001F600" * 100
    windows = chatbox_windows(text, MAX_CHARS, suffix=" [EN->JP]")
    assert all(vlen(w) <= MAX_CHARS and w.endswith(" [EN->JP]") for w in windows)
    jp = "あ" * 300
    windows = chatbox_windows(jp, MAX_CHARS, suffix=" [EN->JP]")
    assert "".join(w[:-len(" [EN->JP]")] for w in windows) == jp


def test_smallest_max_chars_keeps_the_tag():
    assert all(w.endswith(" [EN->JP]") and vlen(w) <= 16 for w in chatbox_windows("hello there friend", 16, suffix=" [EN->JP]"))


def test_sounds_are_short_and_not_connors():
    for kind in ("chatbox_start", "chatbox_stop", "chatbox_fail"):
        assert kind in earcons.KINDS and len(earcons.earcon(kind)) / earcons.RATE < 0.4
    ours = [earcons.earcon(k) for k in ("chatbox_start", "chatbox_stop")]
    theirs = [earcons.earcon(k) for k in ("listen_start", "listen_stop", "continuous_on", "continuous_off")]
    for a in ours:
        for b in theirs:
            assert len(a) != len(b) or not np.array_equal(a, b)


# ------------------------------------------------------------------ plans
def cfg(env=None, **kw):
    base = dict(speech_mode="hold", speech_engine="whisper", speech_language="en",
                speech_wake_word="chatbox", translate_enabled=False, translate_engine="gemma", translate_to="ja")
    return types.SimpleNamespace(**{**base, **kw})


def test_plan_azure_translation_replaces_the_engine():
    plan, why = make_plan(cfg(speech_engine="webspeech", translate_enabled=True, translate_engine="azure"))
    assert not why and plan.recognizer == "azure_translate" and plan.tag == "[EN->JP]" and plan.target == "ja"


@pytest.mark.parametrize("engine, translator", [("gemma", "gemma"), ("translategemma", "translategemma"),
                                                ("whisper_claude", "llm")])
def test_plan_local_translation_uses_whisper(engine, translator):
    plan, _ = make_plan(cfg(speech_engine="azure", translate_enabled=True, translate_engine=engine))
    assert plan.recognizer == "whisper" and plan.translator == translator


def test_plan_translates_from_the_speech_language():
    """translate_from is gone: the language you speak is also the one translated from."""
    plan, _ = make_plan(cfg(speech_language="ko", translate_enabled=True))
    assert (plan.language, plan.locale, plan.tag) == ("ko", "ko-KR", "[KR->JP]")
    plan, _ = make_plan(cfg(speech_language="ko", translate_enabled=False))
    assert plan.language == "ko" and plan.tag == ""


def test_plan_takes_its_pause_from_silence_to_end_and_stops_after_two_minutes():
    plan, _ = make_plan(cfg(), 450)
    assert (plan.pause_ms, plan.idle_off_s) == (450, 120.0) and make_plan(cfg())[0].pause_ms == 700


def test_plan_voice_mode_is_local_only():
    plan, _ = make_plan(cfg(speech_mode="voice", speech_engine="azure"))
    assert plan.recognizer == "whisper"
    plan, why = make_plan(cfg(speech_mode="voice", translate_enabled=True, translate_engine="azure"))
    assert plan is None and "bill" in why


def test_plan_parakeet_is_local_not_a_stream():
    plan, why = make_plan(cfg(speech_engine="parakeet"))
    assert not why and plan.recognizer == "parakeet" and not plan.stream


@pytest.mark.parametrize("settings", [dict(speech_language="ja"),
                                      dict(speech_mode="voice", speech_language="ja"),
                                      dict(translate_enabled=True, speech_language="ja", translate_to="en")])
def test_plan_parakeet_only_hears_english(settings):
    plan, why = make_plan(cfg(speech_engine="parakeet", **settings))
    assert not why and plan.recognizer == "whisper" and not plan.stream


@pytest.mark.parametrize("settings", [dict(speech_mode="voice"),
                                      dict(translate_enabled=True, translate_engine="gemma"),
                                      dict(translate_enabled=True, translate_engine="translategemma"),
                                      dict(translate_enabled=True, translate_engine="whisper_claude")])
def test_plan_parakeet_stays_for_english_on_this_pc(settings):
    assert make_plan(cfg(speech_engine="parakeet", **settings))[0].recognizer == "parakeet"


def test_plan_azure_translation_still_replaces_parakeet():
    plan, _ = make_plan(cfg(speech_engine="parakeet", translate_enabled=True, translate_engine="azure"))
    assert plan.recognizer == "azure_translate"


@pytest.mark.parametrize("settings", [dict(), dict(speech_mode="voice"),
                                      dict(translate_enabled=True, translate_engine="gemma"),
                                      dict(translate_enabled=True, translate_engine="whisper_claude")])
def test_plan_parakeet_gpu_is_local_for_english(settings):
    plan, why = make_plan(cfg(speech_engine="parakeet_gpu", **settings))
    assert not why and plan.recognizer == "parakeet_gpu" and not plan.stream


@pytest.mark.parametrize("settings", [dict(speech_language="ja"), dict(speech_mode="voice", speech_language="ja"),
                                      dict(translate_enabled=True, speech_language="ja", translate_to="en")])
def test_plan_parakeet_gpu_only_hears_english(settings):
    plan, why = make_plan(cfg(speech_engine="parakeet_gpu", **settings))
    assert not why and plan.recognizer == "whisper" and not plan.stream


async def test_parakeet_gpu_runs_like_whisper_and_opens_no_stream(make):
    env = await make(speech_mode="hold", speech_engine="parakeet_gpu")
    env.stt.script = ["hello there"]
    await env.press(True)
    await env.say()
    await env.press(False)
    assert await env.sent() == ["hello there"]
    assert env.voice.streams == [] and env.opened[-1] == ("parakeet_gpu", "en")


async def test_parakeet_gpu_with_japanese_says_whisper_is_used(make):
    env = await make(speech_mode="hold", speech_engine="parakeet_gpu", speech_language="ja")
    st = env.speech.status
    assert st["recognizer"] == "whisper" and st["note"] == speech_mod.ENGLISH_ONLY and not st["problem"]


async def test_parakeet_gpu_unavailable_says_so(make):
    env = await make(speech_mode="hold", speech_engine="parakeet_gpu")
    env.voice.parakeet_gpu_why = "not installed"
    st = env.speech.status
    assert st["note"] == speech_mod.GPU_NOT_AVAILABLE and not st["problem"]


async def test_parakeet_runs_like_whisper_and_opens_no_stream(make):
    env = await make(speech_mode="hold", speech_engine="parakeet")
    env.stt.script = ["hello there"]
    await env.press(True)
    await env.say()
    await env.press(False)
    assert await env.sent() == ["hello there"]
    assert env.voice.streams == [] and env.opened[-1] == ("parakeet", "en")
    assert env.stt.calls[0]["language"] == "en" and env.stt.loads == 1


async def test_parakeet_with_japanese_says_whisper_is_used(make):
    env = await make(speech_mode="hold", speech_engine="parakeet", speech_language="ja")
    st = env.speech.status
    assert st["recognizer"] == "whisper" and st["note"] == speech_mod.ENGLISH_ONLY and not st["problem"]
    env.stt.script = ["こんにちは"]
    await env.press(True)
    await env.say()
    await env.press(False)
    await env.sent()
    assert env.opened[-1] == ("whisper", "ja")


async def test_parakeet_missing_says_whisper_is_used(make):
    env = await make(speech_mode="hold", speech_engine="parakeet")
    env.voice.parakeet_why = "not installed"
    st = env.speech.status
    assert st["note"] == speech_mod.NOT_AVAILABLE and not st["problem"]


async def test_changing_local_engine_reopens_the_recognizer(make):
    env = await make(speech_mode="hold", speech_engine="whisper")
    for engine, text in (("whisper", "first"), ("parakeet", "second")):
        env.set(speech_engine=engine)
        env.stt.script = [text]
        await env.press(True)
        await env.say()
        await env.press(False)
        await env.sent(1 if text == "first" else 2)
    assert env.opened[-1] == ("parakeet", "en")
    assert env.stt.closes == 1 and env.stt.loads == 2


def test_plan_same_language_says_so():
    plan, why = make_plan(cfg(translate_enabled=True, translate_to="en"))
    assert plan is None and why == speech_mod.SAME_LANGUAGE


# ------------------------------------------------------------------ hold and toggle
async def test_hold_sends_plain_text_and_nothing_of_connor(make):
    env = await make(speech_mode="hold")
    env.stt.script = ["hello there"]
    await env.press(True)
    assert env.voice.sounds == ["chatbox_start"] and env.voice.reserved == {speech_mod.OWNER}
    assert env.sender.typing() == [True]
    await env.say(0.6, tail=2.0)                      # a pause doesn't end it: the key does
    assert env.sender.chat_texts() == []
    await env.press(False)
    assert await env.sent() == ["hello there"]
    assert env.voice.sounds == ["chatbox_start", "chatbox_stop"] and not env.voice.reserved
    assert env.stt.calls[0]["language"] == "en" and env.stt.calls[0]["speech_s"] > 0
    await env.until(env.pending_done)
    assert not any(t.startswith(("stt.", "chat.", "card")) or t == "state" for t in env.types())


async def test_hold_with_two_phrases_is_one_message(make):
    env = await make(speech_mode="hold")
    env.stt.script = ["both phrases"]
    await env.press(True)
    await env.say(0.5, tail=3.0)
    await env.say(0.5)
    await env.press(False)
    await env.sent()
    assert len(env.stt.calls) == 1 and env.stt.calls[0]["n"] > 3 * SR


async def test_toggle_runs_from_press_to_press(make):
    env = await make(speech_mode="toggle")
    env.stt.script = ["toggled"]
    await env.press(True)
    await env.press(False)
    assert env.speech._session is not None            # the key-up doesn't end it
    await env.say()
    await env.press(True)
    await env.press(False)
    assert await env.sent() == ["toggled"] and env.speech._session is None


async def test_a_quick_tap_leaves_nothing_open(make):
    env = await make(speech_mode="hold")
    env.speech.pressed(True)
    env.speech.pressed(False)                         # before the loop got to the press
    await env.settled()
    assert env.speech._session is None and not env.voice.reserved and env.mics == []
    env.speech.pressed(True)
    await asyncio.sleep(0)                            # while the mic is opening
    env.speech.pressed(False)
    await env.settled()
    assert env.speech._session is None and not env.voice.reserved
    assert env.speech.status["note"] == "Nothing heard." and env.mic().stopped


async def test_silence_and_fillers_send_nothing(make):
    env = await make(speech_mode="hold")
    await env.press(True)
    await env.press(False)
    assert env.stt.calls == []                        # no speech: Whisper isn't even asked
    env.stt.script = ["um"]
    await env.press(True)
    await env.say()
    await env.press(False)
    await env.until(lambda: env.stt.calls)
    await env.until(env.pending_done)
    env.stt.script = [""]
    await env.press(True)
    await env.say()
    await env.press(False)
    await env.until(lambda: len(env.stt.calls) == 2)
    await env.until(env.pending_done)
    assert env.sender.chat_texts() == []


async def test_typing_stays_off_when_the_chatbox_settings_say_so(make):
    env = await make(speech_mode="hold", show_typing=False)
    env.stt.script = ["no bubble"]
    await env.press(True)
    await env.say()
    await env.press(False)
    await env.sent()
    assert env.sender.typing() == []


async def test_speech_works_with_connors_replies_switched_off(make):
    env = await make(speech_mode="hold", chatbox_enabled=False)
    env.stt.script = ["still mine"]
    await env.press(True)
    await env.say()
    await env.press(False)
    assert await env.sent() == ["still mine"]


async def test_off_means_off(make):
    env = await make(speech_mode="hold")
    env.set(speech_enabled=False)
    await env.press(True)
    assert env.speech._session is None and env.mics == []


async def test_stuck_key_closes_the_mic(make, monkeypatch):
    monkeypatch.setattr(speech_mod, "PRESS_LIMIT_S", 0.02)
    env = await make(speech_mode="hold")
    await env.press(True)
    await env.until(lambda: env.speech._session is None)
    assert env.mic().stopped and not env.voice.reserved


# ------------------------------------------------------------------ continuous
async def test_continuous_each_pause_sends_until_pressed_again(make):
    env = await make(speech_mode="continuous", speech_pause_ms=300)
    env.stt.script = ["first line", "second line"]
    await env.press(True)
    await env.press(False)
    assert env.sender.typing() == []                  # listening isn't typing: only hearing is
    await env.say(0.5, tail=0.5)
    assert await env.sent() == ["first line"]
    assert env.speech._session is not None
    await env.say(0.5, tail=0.5)
    assert await env.sent(2) == ["first line", "second line"]
    await env.press(True)
    assert env.speech._session is None and env.voice.sounds == ["chatbox_start", "chatbox_stop"]


async def test_continuous_stops_by_itself(make):
    env = await make(speech_mode="continuous")
    await env.press(True)
    env.speech._session.listener.idle_off_s = 0.01
    await asyncio.sleep(0.03)
    env.mic().feed(np.zeros(4 * WINDOW, np.float32))
    await env.until(lambda: env.speech._session is None)
    await env.settled()
    assert env.voice.sounds[-1] == "chatbox_stop" and "Stopped" in env.speech.status["note"]


async def test_changed_settings_end_a_session_made_for_the_old_ones(make):
    env = await make(speech_mode="continuous")
    await env.press(True)
    env.set(speech_language="ko")
    env.speech.settings_changed()
    await env.settled()
    assert env.speech._session is not None and env.speech._session.plan.language == "ko"
    env.set(speech_enabled=False)
    env.speech.settings_changed()
    await env.settled()
    assert env.speech._session is None and env.mic().stopped


@pytest.mark.parametrize("mode", ["continuous", "voice"])
async def test_changing_silence_to_end_reaches_the_running_session(make, mode):
    env = await make(speech_mode=mode, speech_pause_ms=300)
    if mode != "voice":
        await env.press(True)
    else:
        await env.until(lambda: env.speech._session is not None)
    assert env.speech._session.plan.pause_ms == 300
    env.set(speech_language="ko")                     # an earlier edit: settings_changed has now seen these settings
    await env.settled()
    assert env.speech._session.plan.language == "ko" and env.speech._session.plan.pause_ms == 300
    env.core.settings.update({"stt": {"endpoint_silence_ms": 1200}})      # nothing else changed: no modules key
    await env.settled()
    assert env.speech._session is not None and env.speech._session.plan.pause_ms == 1200


# ------------------------------------------------------------------ translation
async def test_translated_line_gets_the_tag(make):
    env = await make(speech_mode="hold", translate_enabled=True, translate_to="ja")
    env.stt.script = ["Hello there"]
    env.tr.out = "こんにちは"
    await env.press(True)
    await env.say()
    await env.press(False)
    assert await env.sent() == ["こんにちは [EN->JP]"]
    assert env.tr.calls == [("Hello there", "en", "ja", "gemma")]


async def test_claude_translator_is_leased_for_its_engine(make):
    env = await make(speech_mode="hold", translate_enabled=True, translate_engine="whisper_claude", translate_to="ko")
    env.stt.script = ["hi"]
    await env.press(True)
    await env.say()
    await env.press(False)
    assert await env.sent() == ["<hi> [EN->KR]"]
    assert env.tr.loaded == ["llm"]


async def test_long_translation_scrolls_with_the_tag_on_every_message(make):
    env = await make(speech_mode="hold", translate_enabled=True)
    env.stt.script = ["a long one"]
    env.tr.out = " ".join(f"word{i}" for i in range(80))
    await env.press(True)
    await env.say()
    await env.press(False)
    await env.until(env.pending_done)
    texts = env.sender.chat_texts()
    assert len(texts) > 1 and all(t.endswith(" [EN->JP]") and vlen(t) <= 144 for t in texts)


async def test_translator_error_is_shown_and_nothing_is_sent(make):
    env = await make(speech_mode="hold", translate_enabled=True)
    env.stt.script = ["hello"]
    env.tr.error = "The translator stopped answering."
    await env.press(True)
    await env.say()
    await env.press(False)
    await env.until(lambda: env.speech.problem)
    await env.until(lambda: "notify" in env.types())
    assert env.sender.chat_texts() == [] and "chatbox_fail" in env.voice.sounds
    notes = [d for t, d in env.events if t == "notify"]
    assert notes[0]["text"] == "The translator stopped answering." and notes[0]["speak"] is False and notes[0]["silent"]


async def test_a_translation_that_failed_its_check_goes_nowhere(make):
    env = await make(speech_mode="hold", translate_enabled=True)
    env.stt.script = ["hello"]
    env.tr.dropped = "failed_check"
    await env.press(True)
    await env.say()
    await env.press(False)
    await env.until(lambda: env.speech.problem == speech_mod.FAILED_CHECK)
    assert env.sender.chat_texts() == []


async def test_azure_translation_replaces_recognition(make):
    env = await make(speech_mode="hold", speech_engine="whisper", translate_enabled=True, translate_engine="azure")
    env.voice.stream_text = "hello there"
    env.voice.stream_translation = "こんにちは"
    await env.press(True)
    await env.say()
    await env.press(False)
    assert await env.sent() == ["こんにちは [EN->JP]"]
    s = env.voice.streams[0]
    assert (s.language, s.to_lang) == ("en-US", "ja") and s.pushed > 0
    assert env.stt.calls == [] and env.stt.loads == 0 and env.tr.calls == []
    assert env.voice.usage == [1.5]


async def test_azure_translation_gets_the_output_check(make):
    env = await make(speech_mode="hold", translate_enabled=True, translate_engine="azure")
    env.voice.stream_text = "hello there my friend"
    env.voice.stream_translation = "hello there my friend"      # an echo, not a translation
    await env.press(True)
    await env.say()
    await env.press(False)
    await env.until(lambda: env.speech.problem == speech_mod.FAILED_CHECK)
    assert env.sender.chat_texts() == []


@pytest.mark.parametrize("engine", ["azure", "webspeech"])
async def test_streaming_engines_open_only_when_speech_starts(make, engine):
    env = await make(speech_mode="continuous", speech_engine=engine, speech_language="ko", speech_pause_ms=300)
    await env.press(True)
    env.mic().feed(np.zeros(SR, np.float32))
    await env.drain()
    assert env.voice.streams == []                    # silence costs nothing
    await env.say(0.5, tail=0.5)
    assert await env.sent() == ["from the stream"]
    assert env.voice.streams[0].language == "ko-KR"
    assert env.voice.usage == ([1.5] if engine == "azure" else [])


async def test_a_stream_error_is_shown(make):
    env = await make(speech_mode="hold", speech_engine="azure")
    env.voice.stream_text = ""
    await env.press(True)
    await env.say()
    env.voice.streams[0].error = "Azure Speech authentication failed: key rejected"
    await env.press(False)
    await env.until(lambda: "authentication" in env.speech.problem)
    assert env.sender.chat_texts() == []


# ------------------------------------------------------------------ not ready: never silent
@pytest.mark.parametrize("settings, breaks, text", [
    (dict(translate_enabled=True), lambda e: setattr(e.tr, "why", "Install the local translator first."), "Install the local"),
    (dict(translate_enabled=True), lambda e: setattr(e.tr, "no_pair", "It can't translate Cantonese."), "Cantonese"),
    (dict(speech_engine="azure"), lambda e: setattr(e.voice, "stream_why", "Azure Speech key/region not set"), "Azure Speech key"),
    (dict(translate_enabled=True, translate_engine="azure"), lambda e: setattr(e.voice, "stream_why", "no key"), "no key"),
    (dict(), lambda e: setattr(e.stt, "why", "Speech recognition isn't running."), "isn't running"),
])
async def test_an_unready_engine_says_why(make, settings, breaks, text):
    env = await make(speech_mode="hold", **settings)
    breaks(env)
    await env.press(True)
    await env.until(lambda: "notify" in env.types())
    assert text in env.speech.status["problem"] and "chatbox_fail" in env.voice.sounds
    assert env.mics == [] and not env.voice.reserved and env.sender.chat_texts() == []
    assert env.speech.check()


async def test_a_dead_mic_says_why_and_lets_go(make):
    env = await make(BrokenMic, speech_mode="hold")
    await env.press(True)
    await env.until(lambda: "notify" in env.types())
    assert "microphone" in env.speech.problem.lower() and not env.voice.reserved and env.speech._session is None


async def test_a_model_that_wont_load_says_why_and_closes(make):
    env = await make(speech_mode="continuous", translate_enabled=True)
    def boom():
        raise TranslatorError("The translator couldn't start.")
    original = FakeLease.load
    FakeLease.load = lambda self: boom()
    try:
        await env.press(True)
        await env.until(lambda: env.speech.problem == "The translator couldn't start.")
        await env.until(lambda: env.speech._session is None)
        await env.settled()
    finally:
        FakeLease.load = original
    assert env.mic().stopped and not env.voice.reserved


async def test_a_failed_send_has_a_sound(make):
    env = await make(speech_mode="hold")
    env.sender.send = lambda packet, host, port: False
    env.stt.script = ["lost"]
    await env.press(True)
    await env.say()
    await env.press(False)
    await env.until(lambda: "chatbox_fail" in env.voice.sounds)
    assert env.speech.problem


async def test_sounds_follow_the_one_sounds_switch(make):
    env = await make(speech_mode="hold")
    env.core.settings.update({"general": {"sound_effects": False}})
    await env.press(True)
    await env.press(False)
    assert env.voice.sounds == []


# ------------------------------------------------------------------ sharing the mic with Connor
async def test_while_connor_listens_the_chatbox_hears_nothing(make):
    env = await make(speech_mode="continuous", speech_pause_ms=300)
    env.stt.script = ["after him"]
    await env.press(True)
    await env.hub.set_state(listening=True)
    assert env.speech.status["state"] == "paused"
    await env.say(0.5, tail=0.5)
    await env.until(env.pending_done)
    assert env.stt.calls == []
    await env.hub.set_state(listening=False)
    assert env.speech.status["state"] == "listening"
    await env.say(0.5, tail=0.5)
    assert await env.sent() == ["after him"]


async def test_opening_while_connor_listens_starts_paused(make):
    env = await make(speech_mode="hold")
    await env.hub.set_state(listening=True)
    await env.press(True)
    assert env.speech.status["state"] == "paused"
    await env.say(0.5)
    await env.press(False)
    await env.until(env.pending_done)
    assert env.stt.calls == [] and env.sender.chat_texts() == []


async def test_words_said_before_connor_took_the_mic_still_go(make):
    env = await make(speech_mode="hold")
    env.stt.script = ["before"]
    await env.press(True)
    await env.say(0.5)
    await env.hub.set_state(listening=True)
    await env.say(0.5)
    await env.press(False)
    assert await env.sent() == ["before"]


async def test_connor_speaking_is_not_interrupted_and_his_words_are_dropped(make):
    env = await make(speech_mode="hold")
    env.voice.is_speaking = True
    env.voice.spoken = ["The weather today is sunny and warm."]
    env.stt.script = ["the weather today is sunny and warm"]
    await env.press(True)
    await env.say()
    await env.press(False)
    await env.until(lambda: env.stt.calls)
    await env.until(env.pending_done)
    assert env.sender.chat_texts() == []
    env.stt.script = ["completely different words here"]
    await env.press(True)
    await env.say()
    await env.press(False)
    assert await env.sent() == ["completely different words here"]


async def test_continuous_drops_what_starts_over_connor(make):
    env = await make(speech_mode="continuous", speech_pause_ms=300)
    env.stt.script = ["should not be asked"]
    await env.press(True)
    env.voice.player.busy = True
    await env.say(0.5, tail=0.5)
    await env.until(env.pending_done)
    assert env.stt.calls == [] and env.sender.chat_texts() == []


# ------------------------------------------------------------------ voice activated
async def test_voice_mode_starts_by_itself_and_keeps_everything_else_in(make, caplog):
    caplog.set_level(logging.DEBUG)
    env = await make(speech_mode="voice", speech_pause_ms=300)
    await env.until(lambda: env.speech._session is not None)
    assert env.speech.status["state"] == "waiting" and env.voice.sounds == [] and not env.voice.reserved
    env.events.clear()
    env.stt.script = [PRIVATE]
    await env.say(0.5, tail=0.5)
    await env.until(lambda: env.stt.calls)
    await env.until(lambda: env.speech._jobs.empty())
    await asyncio.sleep(0.02)
    await env.settled()
    assert env.events == [] and env.sender.packets == [] and env.voice.sounds == []
    assert PRIVATE not in "\n".join(r.getMessage() for r in caplog.records)
    assert PRIVATE not in json.dumps(env.speech.status)


async def test_voice_mode_sends_only_what_follows_the_wake_word(make):
    env = await make(speech_mode="voice", speech_pause_ms=300)
    await env.until(lambda: env.speech._session is not None)
    env.stt.script = ["Chatbox, hello everyone"]
    await env.say(0.5, tail=0.5)
    assert await env.sent() == ["hello everyone"]
    assert env.speech._session is not None and env.voice.sounds == ["chatbox_stop"]


async def test_voice_mode_ignores_a_wake_word_in_the_middle(make):
    env = await make(speech_mode="voice", speech_pause_ms=300)
    await env.until(lambda: env.speech._session is not None)
    env.stt.script = ["did you look at the chatbox on that thing"]
    await env.say(0.5, tail=0.5)
    await env.until(lambda: env.stt.calls)
    await env.until(lambda: env.speech._jobs.empty())
    await asyncio.sleep(0.02)
    assert env.sender.chat_texts() == [] and env.voice.sounds == []


async def test_voice_mode_bare_wake_word_then_the_next_sentence(make):
    env = await make(speech_mode="voice", speech_pause_ms=300, translate_enabled=True)
    await env.until(lambda: env.speech._session is not None)
    env.stt.script = ["chatbox", "good morning"]
    await env.say(0.5, tail=0.5)
    await env.until(lambda: env.voice.sounds == ["chatbox_start"])
    assert env.voice.reserved == {speech_mod.OWNER} and env.sender.typing() == [True]
    await env.say(0.5, tail=0.5)
    assert await env.sent() == ["<good morning> [EN->JP]"]
    await env.until(lambda: env.voice.sounds == ["chatbox_start", "chatbox_stop"])
    assert not env.voice.reserved


async def test_voice_mode_window_runs_out(make):
    env = await make(speech_mode="voice", speech_pause_ms=300)
    await env.until(lambda: env.speech._session is not None)
    s = env.speech._session
    s.gated.gate.follow_s = 0.01
    await env.press(True)
    await env.until(lambda: env.voice.sounds == ["chatbox_start", "chatbox_stop"])
    assert not env.voice.reserved and not s.opened


async def test_voice_mode_the_bind_skips_the_wake_word(make):
    env = await make(speech_mode="voice", speech_pause_ms=300)
    await env.until(lambda: env.speech._session is not None)
    env.stt.script = ["no wake word needed"]
    await env.press(True)
    await env.say(0.5, tail=0.5)
    assert await env.sent() == ["no wake word needed"]


async def test_voice_mode_refuses_connors_own_wake_word(make):
    env = await make(speech_mode="hold")
    env.voice.wake = types.SimpleNamespace(wake_word=lambda: "Chatbox")
    env.set(speech_mode="voice")
    env.speech.settings_changed()
    await env.settled()
    assert env.speech._session is None and "wake word" in env.speech.status["problem"]


async def test_leaving_voice_mode_closes_the_mic(make):
    env = await make(speech_mode="voice")
    await env.until(lambda: env.speech._session is not None)
    env.set(speech_mode="hold")
    env.speech.settings_changed()
    await env.settled()
    assert env.speech._session is None and env.mic().stopped


def test_gated_speech_hands_out_only_what_passed():
    gs = GatedSpeech("chatbox")
    stt = FakeSTT()
    stt.script = [PRIVATE, "the chatbox is " + PRIVATE, "chatbox " + "hello"]
    audio = np.zeros(10)
    assert gs.hear(stt, audio, language="en", speech_s=1.0, inside=False) is None
    assert gs.hear(stt, audio, language="en", speech_s=1.0, inside=False) is None
    out = gs.hear(stt, audio, language="en", speech_s=1.0, inside=False)
    assert out.kind == "final" and out.text == "hello"


# ------------------------------------------------------------------ who goes first
async def test_own_speech_goes_before_a_scrolling_reply_and_nothing_is_lost(make):
    env = await make()
    long = " ".join(f"reply{i}" for i in range(120))
    env.svc._on_event("chat.done", {"text": long})
    await env.until(lambda: env.sender.chat_texts())
    before = len(env.sender.chat_texts())
    env.svc.send_own("hello from me", "")
    await env.until(lambda: not (env.svc._job and not env.svc._job.done()), timeout=5)
    texts = env.sender.chat_texts()
    own = texts.index("hello from me")
    assert own <= before + 1                           # a window already past the check may go first
    assert own < len(texts) - 1                        # the reply went on afterwards
    words = " ".join(t for t in texts if t != "hello from me").split()
    assert [f"reply{i}" for i in range(120)] == list(dict.fromkeys(words))


async def test_own_speech_goes_before_live_translation_lines(make):
    env = await make()
    env.svc.send_own("mine first", "[EN->JP]")
    env.svc._on_event("interpreter.subtitle", {"final": True, "translated": "their line", "to_lang": "en"})
    await env.until(lambda: len(env.sender.chat_texts()) == 2, timeout=5)
    assert env.sender.chat_texts() == ["mine first [EN->JP]", "[EN] their line"]


async def test_nothing_cuts_into_a_line_that_is_scrolling(make):
    env = await make()
    env.svc.send_own(" ".join(f"mine{i}" for i in range(60)), "[EN->JP]")
    await env.until(lambda: env.sender.chat_texts())
    env.svc._on_event("interpreter.subtitle", {"final": True, "translated": "their line", "to_lang": "en"})
    await env.until(lambda: env.sender.chat_texts()[-1:] == ["[EN] their line"], timeout=5)
    texts = env.sender.chat_texts()
    assert len(texts) > 2 and all(t.endswith("[EN->JP]") for t in texts[:-1])


async def test_a_line_stays_up_before_the_next_output_replaces_it(make):
    env = await make(scroll_hold_s=3.0)
    env.svc.send_own("read me", "")
    env.svc._on_event("chat.done", {"text": "a reply"})
    await env.until(lambda: len(env.sender.chat_texts()) == 2, timeout=5)
    a, b = [t for t, _ in env.sender.chats()]
    assert b - a >= 3.0


async def test_all_three_keep_the_pacer(make):
    env = await make()
    env.svc._on_event("chat.done", {"text": "a reply"})
    env.svc.send_own("mine", "")
    env.svc._on_event("interpreter.subtitle", {"final": True, "translated": "theirs", "to_lang": "en"})
    await env.until(lambda: len(env.sender.chat_texts()) == 3, timeout=5)
    times = [t for t, _ in env.sender.chats()]
    assert all(b - a >= 1.6 - 1e-6 for a, b in zip(times, times[1:]))


async def test_a_backlog_of_own_lines_drops_the_oldest_and_counts(make):
    env = await make()
    for i in range(9):
        env.svc.send_own(f"line{i}", "")
    assert env.svc.status["speech"]["queued"] == 5 and env.svc.status["speech"]["dropped"] > 0


async def test_empty_text_is_never_sent(make):
    env = await make()
    env.svc.send_own("   ", "[EN->JP]")
    await asyncio.sleep(0.01)
    assert env.sender.chat_texts() == []


async def test_a_reply_finishing_does_not_end_the_typing_bubble(make):
    env = await make(speech_mode="hold")
    await env.press(True)
    env.svc._on_event("chat.done", {"text": ""})
    assert env.sender.typing()[-1] is True
    env.sender.packets.clear()
    env.svc._typing_sent = True
    await env.press(False)
    assert [p for _, p, *_ in env.sender.packets] == [chatbox_typing(False)]


# ------------------------------------------------------------------ status
async def test_status_never_carries_speech_before_it_is_sent(make):
    env = await make(speech_mode="hold")
    st = env.svc.status["speech"]
    assert st["state"] == "ready" and set(st) >= {"state", "mode", "recognizer", "tag", "problem", "queued", "dropped"}


async def test_hotkey_clash_shows_up(make):
    env = await make(speech_mode="hold")
    env.voice.keys_problem = "These keys are already Connor's talk key."
    assert "talk key" in env.svc.status["speech"]["problem"]


# ------------------------------------------------------------------ stopping
async def test_stop_closes_an_open_session(make):
    env = await make(speech_mode="continuous")
    await env.press(True)
    await env.svc.stop()
    assert env.mic().stopped and not env.voice.reserved and env.sender.closed
    assert env.speech._session is None


async def test_a_cancelled_stop_still_finishes(make):
    """A module's teardown limits the wait for stop(). The shutdown must carry on regardless, or the
    mic stays open and reserved with nothing left that knows about it."""
    env = await make(speech_mode="continuous")
    await env.press(True)
    mic = env.mic()
    gate = threading.Event()
    real_stop = mic.stop

    def slow_stop():
        gate.wait(5)
        real_stop()
    mic.stop = slow_stop
    t = asyncio.create_task(env.svc.stop())
    await asyncio.sleep(0.02)
    t.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t
    gate.set()
    await env.until(lambda: env.sender.closed)
    assert mic.stopped and not env.voice.reserved


async def test_stop_during_a_model_load_still_releases_it(make, monkeypatch):
    monkeypatch.setattr(speech_mod, "JOIN_S", 0.02)
    env = await make(speech_mode="continuous")
    env.stt.gate.clear()                               # load() blocks
    await env.press(True)
    await env.svc.stop()
    assert env.stt.closes == 0                         # still loading: stop didn't wait forever
    env.stt.gate.set()
    await env.until(lambda: env.stt.closes == 1)


async def test_a_press_after_stop_does_nothing(make):
    env = await make(speech_mode="hold")
    await env.svc.stop()
    env.speech.pressed(True)
    await env.settled()
    assert env.mics == []


async def test_models_are_released_when_stopped(make):
    env = await make(speech_mode="hold", translate_enabled=True)
    env.stt.script = ["hi"]
    await env.press(True)
    await env.say()
    await env.press(False)
    await env.sent()
    assert env.stt.loads == 1 and env.tr.loaded == ["gemma"]
    await env.svc.stop()
    await env.until(lambda: env.stt.closes == 1 and env.tr.closed == ["gemma"])


async def test_models_are_released_after_a_quiet_while(make, monkeypatch):
    monkeypatch.setattr(speech_mod, "POLL_S", 0.01)
    monkeypatch.setattr(speech_mod, "IDLE_RELEASE_S", 0.02)
    env = await make(speech_mode="hold")
    env.stt.script = ["hi"]
    await env.press(True)
    await env.say()
    await env.press(False)
    await env.sent()
    await env.until(lambda: env.stt.closes == 1)


async def test_engine_change_swaps_the_translator(make):
    env = await make(speech_mode="hold", translate_enabled=True)
    env.stt.script = ["one", "two"]
    await env.press(True)
    await env.say()
    await env.press(False)
    await env.sent()
    env.set(translate_engine="whisper_claude")
    await env.press(True)
    await env.say()
    await env.press(False)
    await env.sent(2)
    assert env.tr.closed == ["gemma"] and env.tr.loaded == ["gemma", "llm"]
