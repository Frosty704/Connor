"""LocalInterpreter and the engine choice, with fakes for capture, Silero, STT and the translator."""
from __future__ import annotations

import asyncio
import json
import threading
import time
import types
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import pytest

from connor.config import SettingsStore
from connor.hub import Hub
from connor.modules.live_translation import local_interpreter as li
from connor.modules.live_translation.local_interpreter import LocalInterpreter, WorkQueue, _Job, whisper_code
from connor.modules.live_translation.module import LiveTranslationModule
from connor.modules.live_translation.service import TranslationService
from connor.modules.live_translation.session import LiveTranslation
from connor.translate import Support, Translation, TranslatorError
from connor.voice import azure_common
from connor.voice.local_stt import SpeechToText, WhisperSTT
from connor.voice.stt_whisper import Transcript

SR = 16000
SPEECH = np.full(int(SR * 0.6), 0.5, np.float32)
GAP = np.zeros(int(SR * 0.6), np.float32)


class Capture:
    def __init__(self, target, on_chunk, rate=16000):
        self.target, self.on_chunk = target, on_chunk
        self.kind, self.device_label, self.error, self.stopped = "loopback", "Speakers (Test)", None, False

    def start(self):
        pass

    def stop(self):
        self.stopped = True

    def feed(self, audio, step=1600):
        for i in range(0, len(audio), step):
            self.on_chunk(audio[i:i + step])


class Vad:
    def prob(self, window):
        return 0.9 if np.abs(window).max() > 0.1 else 0.0


class STT:
    id = "fake"

    def __init__(self, text="hello", language="ja", hold=None):
        self.text, self.language, self.hold = text, language, hold
        self.calls, self.loaded, self.closed, self.lock_ok = [], 0, 0, True

    def ready(self):
        return True, ""

    def load(self):
        self.loaded += 1

    def close(self):
        self.closed += 1

    def transcribe(self, audio, *, language=None, languages=None, speech_s=None):
        self.calls.append({"language": language, "languages": languages, "speech_s": speech_s, "n": len(audio)})
        if self.hold is not None:
            self.hold.wait(5)
        if isinstance(self.text, Exception):
            raise self.text
        text = self.text() if callable(self.text) else self.text
        return Transcript(text, 5, len(audio) / SR, speech_s or 0.0, language or self.language, "fake",
                          "" if text else "empty")


class Tr:
    id, needs_gpu = "fake", True

    def __init__(self, result=None, ready=(True, "")):
        self.result, self._ready = result, ready
        self.calls, self.loaded, self.closed = [], 0, 0

    def ready(self):
        return self._ready

    def supports(self, src, tgt):
        return True

    def load(self):
        self.loaded += 1

    def close(self):
        self.closed += 1

    def translate(self, text, src, tgt, glossary=None):
        self.calls.append((text, src, tgt))
        r = self.result
        if isinstance(r, Exception):
            raise r
        return r or Translation(f"T:{text}", 5, "fake")


class Rig:
    def __init__(self, stt=None, tr=None, frm="ja-JP", to="en", auto=()):
        self.subs, self.errors, self.caps = [], [], []
        self.stt, self.tr = stt or STT(), tr or Tr()

        def make_capture(target, on_chunk, rate=16000):
            self.caps.append(Capture(target, on_chunk, rate))
            return self.caps[-1]
        self.it = LocalInterpreter(self.subs.append, self.errors.append, stt=self.stt, translator=self.tr,
                                   auto_languages=auto, make_capture=make_capture, make_vad=Vad)
        self.info = self.it.start(("loopback", "Speakers (Test)"), frm, to)
        self.cap = self.caps[-1]

    def until(self, cond, seconds=5.0):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if cond():
                return True
            time.sleep(0.005)
        return cond()

    def finals(self):
        return [s for s in self.subs if s["final"]]

    def say(self, *clips):
        for c in clips:
            self.cap.feed(np.concatenate([c, GAP]))


@pytest.fixture
def rig():
    made = []

    def make(**kw):
        made.append(Rig(**kw))
        return made[-1]
    yield make
    for r in made:
        r.it.stop()


@pytest.fixture
def stopped_clock(monkeypatch):
    """Only the audio fed can end a line: a thread that runs late must not pass for a silent loopback."""
    monkeypatch.setattr(li, "time", types.SimpleNamespace(monotonic=lambda: 0.0))


# ---------------------------------------------------------------- the contract
def test_start_reports_like_azure(rig):
    r = rig()
    assert r.info == {"source": "loopback", "from_lang": "ja-JP", "to_lang": "en", "device": "Speakers (Test)"}
    assert r.it.running and r.stt.loaded == 1 and r.tr.loaded == 1


def test_finals_are_translated_in_order_and_keep_the_subtitle_shape(rig):
    texts = iter(["one", "two", "three"])
    r = rig(stt=STT(text=lambda: next(texts)))
    r.say(SPEECH, SPEECH, SPEECH)
    assert r.until(lambda: len(r.finals()) == 3)
    assert [s["original"] for s in r.finals()] == ["one", "two", "three"]
    assert r.finals()[0] == {"original": "one", "translated": "T:one", "final": True, "source": "loopback"}
    assert r.tr.calls[0] == ("one", "ja", "en")
    assert r.stt.calls[0]["language"] == "ja" and r.stt.calls[0]["languages"] is None


def test_interims_carry_source_text_only(rig, stopped_clock):
    r = rig()
    r.cap.feed(np.full(int(SR * 1.4), 0.5, np.float32))
    assert r.until(lambda: r.subs)
    assert r.subs[0] == {"original": "hello", "translated": "", "final": False, "source": "loopback"}
    assert not r.tr.calls                                               # nothing translated yet
    r.cap.feed(GAP)
    assert r.until(lambda: r.finals())
    assert r.subs[-1]["translated"] == "T:hello" and len(r.tr.calls) == 1


def test_endpoint_is_400_ms_and_lines_stop_at_12_s():
    assert li.ENDPOINT_MS == 400 and li.MAX_LINE_S == 12


def test_short_noise_is_no_line(rig):
    r = rig()
    r.say(np.full(int(SR * 0.1), 0.5, np.float32))
    time.sleep(0.15)
    assert not r.subs and not r.stt.calls


def test_silence_after_a_loopback_stops_delivering_ends_the_line(rig):
    """A loopback delivers no frames while nothing plays, so the endpoint must not wait for audio."""
    r = rig()
    r.cap.feed(SPEECH)                                                  # and then nothing at all
    assert r.until(lambda: r.finals())


def test_speech_during_loading_is_ignored():
    """start() hasn't returned, so nothing may reach the session yet."""
    subs = []
    caps = []

    class LateStt(STT):
        def load(self):
            caps[0].feed(np.concatenate([SPEECH, GAP]))

    def make_capture(target, on_chunk, rate=16000):
        caps.append(Capture(target, on_chunk))
        return caps[-1]
    it = LocalInterpreter(subs.append, print, stt=LateStt(), translator=Tr(), make_capture=make_capture, make_vad=Vad)
    it.start(("loopback", None), "ja-JP", "en")
    time.sleep(0.2)
    it.stop()
    assert not subs


# ---------------------------------------------------------------- languages
@pytest.mark.parametrize("value, code", [("ja-JP", "ja"), ("zh-Hans", "zh"), ("pt-pt", "pt"), ("nb", "no"), ("fil", "tl"),
                                         ("", ""), ("en", "en")])
def test_whisper_code(value, code):
    assert whisper_code(value) == code


def test_auto_chooses_among_expected_languages_and_the_target(rig):
    r = rig(frm="", to="es", auto=("en", "ja"))
    r.say(SPEECH)
    assert r.until(lambda: r.finals())
    assert r.stt.calls[0]["language"] is None and r.stt.calls[0]["languages"] == ("en", "ja", "es")
    assert r.tr.calls[0] == ("hello", "ja", "es")                       # the language it found


def test_interims_of_one_line_reuse_its_language(rig, stopped_clock):
    r = rig(frm="", to="en", auto=("en", "ja"))
    r.cap.feed(np.full(int(SR * 1.4), 0.5, np.float32))
    assert r.until(lambda: len(r.stt.calls) == 1)                       # taken, so the next one can't replace it
    r.cap.feed(np.full(int(SR * 1.0), 0.5, np.float32))
    assert r.until(lambda: len(r.stt.calls) == 2)
    assert r.stt.calls[0]["language"] is None and r.stt.calls[1]["language"] == "ja"
    r.cap.feed(GAP)
    assert r.until(lambda: r.finals())
    assert len(r.stt.calls) == 3
    assert r.stt.calls[-1]["language"] is None                          # a final looks at the whole line


def test_no_expected_languages_falls_back_to_whisper_alone(rig):
    r = rig(frm="", to="en")
    r.say(SPEECH)
    assert r.until(lambda: r.finals())
    assert not r.stt.calls[0]["languages"]


# ---------------------------------------------------------------- dropped lines
def test_filler_never_reaches_viewers_unless_one_is_on_screen(rig):
    r = rig(tr=Tr(Translation("", 0, "fake", "filler")))
    r.say(SPEECH)
    assert r.until(lambda: r.tr.calls)
    time.sleep(0.05)
    assert not r.subs
    r.cap.feed(np.full(int(SR * 1.4), 0.5, np.float32))                 # long enough for an interim
    assert r.until(lambda: r.subs)
    r.cap.feed(GAP)
    assert r.until(lambda: r.finals())
    assert r.finals()[-1] == {"original": "hello", "translated": "", "final": True, "source": "loopback"}


def test_a_failed_check_shows_the_source_line_alone(rig):
    r = rig(tr=Tr(Translation("", 3, "fake", "failed_check")))
    r.say(SPEECH)
    assert r.until(lambda: r.finals())
    assert r.finals()[0]["original"] == "hello" and r.finals()[0]["translated"] == ""


def test_a_line_whisper_drops_closes_its_interim(rig, stopped_clock):
    r = rig()
    r.cap.feed(np.full(int(SR * 1.4), 0.5, np.float32))
    assert r.until(lambda: r.subs)
    r.stt.text = ""
    r.cap.feed(GAP)
    assert r.until(lambda: r.finals())
    assert r.finals()[0] == {"original": "hello", "translated": "", "final": True, "source": "loopback"}


# ---------------------------------------------------------------- a slow worker
def job(line, final):
    return _Job(line, np.zeros(1, np.float32), 1.0, final)


def test_queue_keeps_one_interim_and_every_final():
    q = WorkQueue()
    q.put(job(1, False))
    q.put(job(1, False))
    assert q.dropped == 1
    q.put(job(1, True))                                                 # pushes out the waiting interim
    q.put(job(2, False))                                                # a final waits: dropped
    q.put(job(2, True))
    q.put(job(3, True))
    assert q.dropped == 3
    got = [q.get(0) for _ in range(3)]
    assert [(j.line, j.final) for j in got] == [(1, True), (2, True), (3, True)] and q.get(0) is None


def test_behind_drops_interims_never_finals(rig):
    hold = threading.Event()
    texts = iter([f"line {i}" for i in range(50)])
    r = rig(stt=STT(text=lambda: next(texts), hold=hold))
    r.cap.feed(np.full(int(SR * 1.4), 0.5, np.float32))                 # the worker blocks on this interim
    assert r.until(lambda: r.stt.calls)
    r.say(GAP)
    r.say(*[np.full(int(SR * 1.4), 0.5, np.float32)] * 3)               # more lines, each with its interims
    assert r.until(lambda: r.it.jobs.dropped >= 3)
    hold.set()
    assert r.until(lambda: len(r.finals()) == 4)
    assert not r.errors


# ---------------------------------------------------------------- failures
def test_one_bad_line_is_survived(rig):
    calls = []

    class Flaky(Tr):
        def translate(self, text, src, tgt, glossary=None):
            calls.append(text)
            if len(calls) == 1:
                raise TranslatorError("no answer")
            return Translation("fine", 5, "fake")
    r = rig(tr=Flaky())
    r.say(SPEECH, SPEECH)
    assert r.until(lambda: len(r.finals()) == 2)
    assert r.finals()[0]["translated"] == "" and r.finals()[1]["translated"] == "fine" and not r.errors


def test_three_failures_in_a_row_end_the_session_with_plain_text(rig):
    r = rig(tr=Tr(TranslatorError("The local translator stopped responding.")))
    r.say(SPEECH, SPEECH, SPEECH)
    assert r.until(lambda: r.errors)
    assert r.errors == ["The local translator stopped responding."]


def test_recognizer_failures_end_the_session_too(rig):
    r = rig(stt=STT(text=RuntimeError("CUDA out of memory at 0x12")))
    r.say(SPEECH, SPEECH, SPEECH)
    assert r.until(lambda: r.errors)
    assert "0x12" not in r.errors[0]


def test_capture_failure_is_reported(rig):
    r = rig()
    r.cap.error = "capture failed"
    assert r.until(lambda: r.errors)
    assert r.errors == ["Audio capture stopped."]


# ---------------------------------------------------------------- releasing everything
def test_stop_releases_capture_models_and_threads(rig):
    r = rig()
    threads = list(r.it._threads)
    r.it.stop()
    assert r.cap.stopped and r.tr.closed == 1 and r.stt.closed == 1 and not r.it.running
    assert not any(t.is_alive() for t in threads)
    r.it.stop()                                                         # safe twice


def test_translator_is_released_before_whisper(rig):
    order = []
    r = rig()
    r.tr.close = lambda: order.append("translator")
    r.stt.close = lambda: order.append("stt")
    r.it.stop()
    assert order == ["translator", "stt"]


def test_failed_load_releases_what_was_taken():
    class BadTr(Tr):
        def load(self):
            raise TranslatorError("didn't load")
    tr, stt, caps = BadTr(), STT(), []

    def make_capture(target, on_chunk, rate=16000):
        caps.append(Capture(target, on_chunk))
        return caps[-1]
    it = LocalInterpreter(print, print, stt=stt, translator=tr, make_capture=make_capture, make_vad=Vad)
    with pytest.raises(TranslatorError):
        it.start(("loopback", None), "ja-JP", "en")
    assert caps[0].stopped and tr.closed and stt.closed and not it.running


@pytest.mark.parametrize("frm, auto, refused", [("ja-JP", (), "ja"), ("", ("en", "ja"), "ja"), ("ko-KR", (), "")])
def test_a_pair_the_translator_lacks_stops_before_opening_the_device(frm, auto, refused):
    class Picky(Tr):
        def supports(self, src, tgt):
            return Support(src != refused, "no such pair")

    opened = []
    it = LocalInterpreter(print, print, stt=STT(), translator=Picky(), auto_languages=auto,
                          make_capture=lambda *a, **k: opened.append(a) or Capture(*a, **k), make_vad=Vad)
    if refused:
        with pytest.raises(RuntimeError, match="no such pair"):
            it.start(("loopback", "x"), frm, "en")
        assert not opened
    else:
        it.start(("loopback", "x"), frm, "en")
        it.stop()
        assert opened


def test_a_backend_that_is_not_ready_stops_before_opening_the_device():
    caps = []
    it = LocalInterpreter(print, print, stt=STT(), translator=Tr(ready=(False, "needs install")),
                          make_capture=lambda *a, **k: caps.append(1), make_vad=Vad)
    with pytest.raises(RuntimeError, match="needs install"):
        it.start(("loopback", None), "ja-JP", "en")
    assert not caps


def test_stop_during_start_cancels_it():
    loading, go = threading.Event(), threading.Event()

    class Slow(STT):
        def load(self):
            loading.set()
            go.wait(5)
    tr, stt, caps = Tr(), Slow(), []

    def make_capture(target, on_chunk, rate=16000):
        caps.append(Capture(target, on_chunk))
        return caps[-1]
    it = LocalInterpreter(print, print, stt=stt, translator=tr, make_capture=make_capture, make_vad=Vad)
    errors = []

    def start():
        try:
            it.start(("loopback", None), "ja-JP", "en")
        except RuntimeError as e:
            errors.append(str(e))
    t = threading.Thread(target=start)
    t.start()
    assert loading.wait(5)
    it.cancel()
    go.set()
    t.join(5)
    assert not t.is_alive() and errors and tr.loaded == 0 and not it.running and caps[0].stopped


# ---------------------------------------------------------------- the Whisper adapter
class Voice:
    def __init__(self, engine=None):
        self.whisper, self.calls, self.engine = None, [], engine or types.SimpleNamespace(ready=True, transcribe=self.hear)
        self.heard = []

    def hear(self, audio, language, hotwords, **kw):
        self.heard.append((language, hotwords, kw))
        return Transcript("hi", 1, 1.0, 1.0, language or "", "fake")

    async def ensure_whisper(self, user=None):
        self.calls.append(("hold", user))
        self.whisper = self.engine
        return self.engine

    async def release_whisper(self, user):
        self.calls.append(("release", user))


async def test_whisper_stt_holds_decodes_cut_audio_privately_and_releases():
    loop = asyncio.get_running_loop()
    v = Voice()
    a, b = WhisperSTT(v, lambda c: asyncio.run_coroutine_threadsafe(c, loop)), \
        WhisperSTT(v, lambda c: asyncio.run_coroutine_threadsafe(c, loop))
    assert isinstance(a, SpeechToText) and a.ready() == (True, "")
    await asyncio.to_thread(a.close)
    assert not v.calls                                                  # never held, nothing to release
    await asyncio.to_thread(a.load)
    await asyncio.to_thread(b.load)
    assert v.calls[0][1] != v.calls[1][1]                               # each user holds it separately
    await asyncio.to_thread(lambda: a.transcribe(SPEECH, languages=("en", "ja"), speech_s=0.5))
    assert v.heard == [(None, None, {"private": True, "vad": False, "languages": ("en", "ja"), "speech_s": 0.5})]
    v.whisper = None                                                    # a settings change is reloading it
    r = await asyncio.to_thread(lambda: a.transcribe(SPEECH, language="ja"))
    assert r.text == "hi" and v.whisper is v.engine
    await asyncio.to_thread(a.close)
    await asyncio.to_thread(a.close)
    assert [c[0] for c in v.calls].count("release") == 1


async def test_whisper_stt_reports_a_failed_load():
    loop = asyncio.get_running_loop()

    class NoEngine(Voice):
        async def ensure_whisper(self, user=None):
            return None
    s = WhisperSTT(NoEngine(), lambda c: asyncio.run_coroutine_threadsafe(c, loop))
    with pytest.raises(RuntimeError):
        await asyncio.to_thread(s.load)
    assert not WhisperSTT(None, None).ready()[0]


# ---------------------------------------------------------------- with the real session
async def wait_for(cond, n=400):
    for _ in range(n):
        if cond():
            return True
        await asyncio.sleep(0.005)
    return cond()


def session_rig(make):
    hub = Hub()
    hub.bind_loop(asyncio.get_running_loop())
    events = []
    hub.on_event(lambda t, d: events.append((t, json.loads(json.dumps(d)))))

    async def resolve():
        return ("loopback", "Speakers (Test)"), False, ""

    async def persist(sid, data):
        return True
    return LiveTranslation(hub, make_interpreter=make, resolve_target=resolve, backend_ready=lambda: (True, ""),
                           persist=persist), events


async def test_subtitles_reach_the_session_unchanged():
    caps, stt, tr = [], STT(), Tr()

    def make_capture(target, on_chunk, rate=16000):
        caps.append(Capture(target, on_chunk))
        return caps[-1]
    mgr, events = session_rig(lambda s, e: LocalInterpreter(s, e, stt=stt, translator=tr, make_capture=make_capture,
                                                            make_vad=Vad))
    r = await mgr.start("en", "ja")
    assert r["ok"] and r["device"] == "Speakers (Test)" and r["from_lang"] == "ja"
    caps[0].feed(np.concatenate([SPEECH, GAP]))
    assert await wait_for(lambda: mgr.session.lines)
    await mgr.stop()
    subs = [d for t, d in events if t == "interpreter.subtitle"]
    assert subs[-1]["translated"] == "T:hello" and "source" not in subs[-1] and subs[-1]["to_lang"] == "en"
    assert tr.closed and stt.closed


class Stuck:
    """Records whether stop() ever ran."""
    start_timeout_s = 0.05

    def __init__(self, *a):
        self.stopped = threading.Event()
        self.release = threading.Event()

    def start(self, *a):
        self.release.wait(5)
        return {"device": "x"}

    def stop(self):
        self.stopped.set()


async def test_a_cancelled_stop_still_stops_the_interpreter():
    """Cancelled while the shared executor is busy: the stop used to vanish from its queue, with the
    capture open and the models on the GPU, and nothing left that knew about them."""
    loop = asyncio.get_running_loop()
    loop.set_default_executor(ThreadPoolExecutor(1))
    made = []

    class Quick(Stuck):
        def start(self, *a):
            return {"device": "x"}

    def make(s, e):
        made.append(Quick())
        return made[-1]
    mgr, _ = session_rig(make)
    await mgr.start("en", "ja")
    release = threading.Event()
    busy = loop.run_in_executor(None, release.wait)
    try:
        stopping = asyncio.create_task(mgr.stop())
        await asyncio.sleep(0.05)
        stopping.cancel()
        await asyncio.gather(stopping, return_exceptions=True)
        assert await wait_for(made[0].stopped.is_set, 60), "stop() never ran"
    finally:
        release.set()
        await busy


async def test_a_timed_out_start_stops_the_interpreter_on_its_own_thread():
    loop = asyncio.get_running_loop()
    made = []

    def make(s, e):
        made.append(Stuck())
        return made[-1]
    mgr, _ = session_rig(make)
    r = await mgr.start("en", "ja")
    assert not r["ok"] and "timed out" in r["error"]
    assert await wait_for(made[0].stopped.is_set)
    made[0].release.set()
    await loop.run_in_executor(None, lambda: None)


async def test_stopping_during_a_start_cancels_the_loading_interpreter():
    made = []

    class Loading(Stuck):
        start_timeout_s = 5

        def start(self, *a):
            self.loading.set()
            self.stopped.wait(5)
            raise RuntimeError("Starting translation was cancelled.")

        def cancel(self):
            self.stopped.set()

    def make(s, e):
        made.append(Loading())
        made[-1].loading = threading.Event()
        return made[-1]
    mgr, _ = session_rig(make)
    starting = asyncio.create_task(mgr.start("en", "ja"))
    assert await wait_for(lambda: made and made[0].loading.is_set())
    t0 = time.monotonic()
    await mgr.stop()
    assert time.monotonic() - t0 < 2 and not (await starting)["ok"] and not mgr.running


# ---------------------------------------------------------------- engine choice
class FakeCore:
    def __init__(self, hub_, st):
        self.hub, self.settings, self.http = hub_, st, None
        self.services, self.service_errors = {}, {}


class FakeTranslate:
    def __init__(self, ready=(True, "")):
        self._ready, self.leases = ready, []

    def ready(self, engine):
        return self._ready

    def lease(self, engine):
        self.leases.append(engine)
        return Tr()


@pytest.fixture
async def svc(tmp_path, monkeypatch):
    from connor import paths
    monkeypatch.setattr(paths, "CACHE", tmp_path / "cache")
    hub = Hub()
    hub.bind_loop(asyncio.get_running_loop())
    st = SettingsStore(tmp_path / "settings.json")
    st.update({"general": {"sound_effects": False}})
    core = FakeCore(hub, st)
    s = TranslationService(core)
    core.services["live_translation"] = s
    core.services["translate"] = FakeTranslate()
    await s.start()
    yield s, core
    await s.stop()


def set_engine(core, engine):
    core.settings.update({"modules": {"live_translation": {"engine": engine}}})


async def test_azure_stays_the_default(svc):
    s, core = svc
    assert s.engine() == "azure"
    assert core.settings.s.modules.section("live_translation").auto_languages == ["en", "ja"]


@pytest.mark.parametrize("engine, translator", [("gemma", "gemma"), ("translategemma", "translategemma"),
                                                ("whisper_claude", "llm")])
async def test_engine_picks_interpreter_and_translator(svc, engine, translator):
    s, core = svc
    set_engine(core, engine)
    it = s._make_interpreter(print, print)
    assert isinstance(it, LocalInterpreter) and core.services["translate"].leases == [translator]
    assert it.start_timeout_s > 20 and it.auto_languages == ("en", "ja")


@pytest.mark.parametrize("engine, language, want, told", [
    ("parakeet", "en", "parakeet", False),
    ("parakeet", "ja", "whisper", True),         # Parakeet would turn Japanese into English nonsense
    ("parakeet", "", "whisper", True),           # Auto-detect
    ("whisper", "en", "whisper", False),
    ("parakeet_gpu", "en", "parakeet_gpu", False),
    ("parakeet_gpu", "ja", "whisper", True),
    ("parakeet_gpu", "", "whisper", True),
])
async def test_the_source_language_decides_the_recognizer(svc, monkeypatch, engine, language, want, told):
    from connor.voice import local_stt
    s, core = svc
    core.settings.update({"stt": {"engine": engine}})
    core.services["voice"] = types.SimpleNamespace(parakeet_ready=lambda: (True, ""), parakeet_gpu_ready=lambda: (True, ""))
    notes = []

    async def notify(title, text="", level="info", silent=False):
        notes.append(text)
    monkeypatch.setattr(core.hub, "notify", notify)
    assert (await asyncio.to_thread(s._stt_for, language)).id == want
    await asyncio.sleep(0.01)
    assert bool(notes) is told


async def test_the_recognizer_is_chosen_when_the_language_is_known(svc):
    s, core = svc
    set_engine(core, "gemma")
    asked = []

    class Stop(Exception):
        pass

    def make_stt(code):
        asked.append(code)
        raise Stop
    it = s._make_interpreter(print, print)
    it._make_stt = make_stt
    assert it.stt is None
    with pytest.raises(Stop):
        it.start(("loopback", None), "ja-JP", "en")
    assert asked == ["ja"]
    it.stop()                                  # before anything opened: nothing to release


async def test_azure_interpreter_still_built_for_azure(svc):
    from connor.modules.live_translation.interpreter import Interpreter
    s, core = svc
    assert isinstance(s._make_interpreter(print, print), Interpreter)


def status_of(s, core):
    ctx = types.SimpleNamespace(service=lambda name: core.services.get(name))
    return LiveTranslationModule().status(ctx)


async def test_needs_azure_only_with_the_azure_engine(svc, monkeypatch):
    s, core = svc
    monkeypatch.setattr(azure_common, "have_creds", lambda: False)
    st = status_of(s, core)
    assert (st.led, st.text) == ("warn", "Needs Azure Speech") and s.backend_ready()[1] == azure_common.NO_KEY_MSG
    set_engine(core, "gemma")
    assert status_of(s, core).text == "Ready" and s.backend_ready() == (True, "")


async def test_backend_reason_reaches_the_user(svc):
    s, core = svc
    set_engine(core, "gemma")
    core.services["translate"] = FakeTranslate((False, "Install the local translator first."))
    st = status_of(s, core)
    assert st.led == "warn" and "Azure" not in st.text and st.detail == "Install the local translator first."
    r = await s.translation.start("en", "ja")
    assert not r["ok"] and r["error"] == "Install the local translator first."
    del core.services["translate"]
    assert not s.backend_ready()[0]


async def test_a_new_engine_is_a_real_start_not_a_no_op(svc):
    s, core = svc
    made = []

    class Quick:
        def __init__(self, a, b):
            made.append(self)

        def start(self, *a):
            return {"device": "x"}

        def stop(self):
            pass

    async def resolve():
        return ("loopback", None), False, ""

    async def persist(sid, data):
        return True
    s.translation._make, s.translation._resolve, s.translation._persist = Quick, resolve, persist
    s.translation._backend_ready = lambda: (True, "")
    a = await s.translation.start("en", "ja")
    assert a["engine"] == "azure"
    assert (await s.translation.start("en", "ja"))["already"]
    set_engine(core, "gemma")
    b = await s.translation.start("en", "ja")
    assert b["session_id"] != a["session_id"] and b["engine"] == "gemma" and len(made) == 2
