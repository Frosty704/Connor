"""Voice activation (wake word): the gate, the privacy boundary end to end, the Azure hybrid
(post-wake audio only), and audio device refresh. Fakes only: no mic, no Azure, no GPU."""
import asyncio
import json
import logging
import time
import types

import numpy as np
import pytest

from connor import paths
from connor.config import SettingsStore
from connor.hub import Hub
from connor.voice import tuning
from connor.voice.continuous import UtteranceInfo
from connor.voice.stt_whisper import audio_cut_after
from connor.voice.vad import Segment
from connor.voice.wake_gate import WakeGate, WakeMatcher

SR = 16000
# words that are only ever said BEFORE a wake word in these tests: they must never surface
PRIVATE = ("zucchini", "quartz", "lighthouse", "marmalade", "trombone", "velvet")


# ======================================================================== gate
class Clock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


def gate(word="Connor", follow=6.0):
    c = Clock()
    return WakeGate(word, follow, clock=c), c


def test_wake_mid_sentence_emits_only_what_follows():
    g, _ = gate()
    text = "the zucchini is ready Connor, what time is it?"
    out = g.feed(text, final=True)
    assert out.kind == "final" and out.text == "what time is it?"
    assert text[out.start:] == out.text and text[:out.wake_end].endswith("Connor")
    assert g.state == "waiting"


def test_wake_at_end_then_follow_up():
    g, c = gate()
    out = g.feed("I told the lighthouse keeper about Connor", final=True)
    assert out.kind == "wake" and out.text == "" and g.armed
    c.t += 3
    out = g.feed("set a timer for ten minutes", final=True)
    assert out.kind == "final" and out.text == "set a timer for ten minutes" and out.wake_end == 0
    assert g.state == "waiting"
    assert g.feed("and another thing", final=True) is None          # one request per wake


def test_follow_up_window_expires():
    g, c = gate(follow=6)
    g.feed("Connor", final=True)
    c.t += 6.5
    assert g.feed("what about the quartz", final=True) is None
    assert g.state == "waiting"


def test_hold_keeps_window_open_during_a_long_request():
    g, c = gate(follow=6)
    g.feed("Connor", final=True)
    c.t += 5
    assert g.hold()
    c.t += 20                                                        # long sentence
    assert g.feed("tell me a long story", final=True).text == "tell me a long story"


def test_no_wake_word_nothing_leaves_the_gate():
    g, _ = gate()
    for t in ("my marmalade recipe", "quartz and velvet", "", "   "):
        assert g.feed(t, final=False) is None
        assert g.feed(t, final=True) is None
    assert g.state == "waiting"


def test_partials_before_wake_suppressed_after_wake_only_tail():
    g, _ = gate()
    assert g.feed("the trombone", final=False) is None
    assert g.feed("the trombone is loud", final=False) is None
    out = g.feed("the trombone is loud Connor", final=False)
    assert out.kind == "wake"
    out = g.feed("the trombone is loud Connor play", final=False)
    assert out.kind == "partial" and out.text == "play"
    out = g.feed("the trombone is loud Connor play some music", final=True)
    assert out.kind == "final" and out.text == "play some music"


@pytest.mark.parametrize("heard", ["Conner what time is it", "Konnor what time is it", "Conor, what time is it",
                                   "Connor's what time is it", "con nor what time is it", "CONNOR what time is it",
                                   "hey connor... what time is it"])
def test_mishearings_wake(heard):
    out = WakeGate("Connor").feed(heard, final=True)
    assert out is not None and out.kind == "final" and out.text.endswith("what time is it")


@pytest.mark.parametrize("text", ["meet me at the corner", "it's an honor", "pros and con or", "connect the cable",
                                  "a cannon fired", "the conference starts", "Conan the movie", "Connie said hi",
                                  "corner shop owner", "the con was obvious", "concern noted", "my coroner friend"])
def test_ordinary_words_do_not_wake(text):
    g = WakeGate("Connor")
    assert g.feed(text, final=True) is None and g.feed(text, final=False) is None


def test_custom_multi_word_wake_and_arm_by_button():
    g, c = gate("hey nova")
    assert g.feed("hey nova turn it down", final=True).text == "turn it down"
    assert g.feed("nova turn it down", final=True) is None           # only the full phrase
    g.arm()
    assert g.feed("open the calendar", final=True).text == "open the calendar"


def test_authorized_strips_repeated_wake_word():
    g, _ = gate()
    g.arm()
    assert g.authorized("Connor, what's the weather", final=False).text == "what's the weather"
    assert g.armed                                                   # partials don't close it
    assert g.authorized("what's the weather").text == "what's the weather" and not g.armed


def test_short_wake_word_exact_only():
    m = WakeMatcher("Max")
    assert m.find("max play music") is not None
    assert m.find("mix play music") is None and m.find("macs play music") is None


def test_audio_cut_after_word_timestamps():
    words = [("Hey", 0.0, 0.3), (" Connor,", 0.3, 0.6), (" what", 0.9, 1.2), (" time", 1.2, 1.5)]
    text = "".join(w for w, _, _ in words)
    out = WakeGate("Connor").feed(text, final=True)
    cut = audio_cut_after(words, out.wake_end)
    assert 0.6 * SR <= cut < 0.9 * SR                                # after the wake word, before the request


# (real speech: tests/voice/wake_cut_check.py - a manual GPU check, kept out of the suite because a
# second CUDA model in the test process destabilises interpreter teardown)


# ======================================================================== service fixtures
class FakeCore:
    def __init__(self, hub_, st):
        self.hub, self.settings, self.http = hub_, st, None
        self.services, self.service_errors = {}, {}


class FakeMic:
    made = []

    def __init__(self, feed):
        self.feed, self.started, self.stopped = feed, False, False
        FakeMic.made.append(self)

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True


class FakeWhisper:
    ready = True
    model_name, want_device, compute_type = "large-v3-turbo", "cuda", "int8_float16"   # = settings defaults

    def unload(self):
        pass

    def __init__(self):
        self.script: list = []
        self.calls: list = []

    def transcribe(self, audio, language=None, hotwords=None, private=False, words=False, vad=True, speech_s=None):
        self.calls.append({"hotwords": hotwords or "", "private": private, "words": words, "n": len(audio),
                           "vad": vad, "speech_s": speech_s})
        text, wl = self.script.pop(0) if self.script else ("", None)
        return types.SimpleNamespace(text=text, words=wl if words else None, dropped="", audio_s=1.0,
                                     speech_s=1.0, ms=5)


class FakeAzure:
    instances: list = []
    script: list = []

    def __init__(self, language, on_partial=None, phrases=None, profanity="masked"):
        self.on_partial, self.pushed, self.started, self.prepared, self.error = on_partial, [], False, False, None
        FakeAzure.instances.append(self)

    def prepare(self):
        self.prepared = True

    def push(self, a):
        self.pushed.append(np.array(a, np.float32, copy=True))

    @property
    def seconds_pushed(self):
        return sum(len(p) for p in self.pushed) / SR

    def start(self):
        self.started = True

    def finish(self, timeout=6.0):
        r = FakeAzure.script.pop(0) if FakeAzure.script else ""
        if isinstance(r, Exception):
            self.error = str(r)
            return ""
        return r

    def abort(self):
        pass

    @property
    def audio(self):
        return np.concatenate(self.pushed) if self.pushed else np.zeros(0, np.float32)


@pytest.fixture
async def wake(monkeypatch, tmp_path, caplog):
    from connor import secrets
    from connor.voice import azure_common, stt_azure
    from connor.voice import service as vs
    monkeypatch.setattr(secrets, "get", lambda name: None)
    monkeypatch.setattr(paths, "CACHE", tmp_path / "cache")
    monkeypatch.setattr(stt_azure, "AzureSTTSession", FakeAzure)
    FakeAzure.instances, FakeAzure.script, FakeMic.made = [], [], []
    caplog.set_level(logging.DEBUG)
    h = Hub()
    h.bind_loop(asyncio.get_running_loop())
    events: list = []
    h.on_event(lambda t, d: events.append((t, json.loads(json.dumps(d, default=str)))))
    st = SettingsStore(tmp_path / "settings.json")
    st.update({"general": {"sound_effects": False}, "stt": {"engine": "whisper"}})
    svc = vs.create(FakeCore(h, st))
    svc.hotkeys.start = lambda b: None
    svc._start_whisper_load = lambda: None
    svc.mic_factory = FakeMic
    fw = FakeWhisper()
    svc.whisper = fw

    async def ensure():
        return fw
    svc._ensure_whisper = ensure
    agent: list = []

    async def on_utt(text, meta):
        agent.append((text, meta))
    svc.on_utterance(on_utt)
    await svc.start()
    env = types.SimpleNamespace(svc=svc, hub=h, st=st, events=events, agent=agent, whisper=fw,
                                caplog=caplog, azure=azure_common, monkeypatch=monkeypatch)
    yield env
    await svc.stop()


async def settle(n=30):
    for _ in range(n):
        await asyncio.sleep(0.01)


def seg_info(n=SR, audio=None, check_echo=False):
    a = audio if audio is not None else np.zeros(n, np.float32)
    return UtteranceInfo(Segment(a, 0.0, len(a) / SR, len(a) / SR * 1000, closed_s=len(a) / SR + 0.7),
                         False, False, 0.0, check_echo)


async def enable_wake(env, **stt):
    env.st.update({"hotkeys": {"talk_mode": "wake"}, "stt": stt})
    for _ in range(100):
        if env.svc.wake.running or env.svc.wake.blocked:
            break
        await asyncio.sleep(0.01)
    await settle(3)


def assert_no_private(env):
    blob = json.dumps(env.events).lower()
    logs = "\n".join(r.getMessage() for r in env.caplog.records).lower()
    agent = json.dumps(env.agent).lower()
    hot = json.dumps([c["hotwords"] for c in env.whisper.calls]).lower()
    for w in PRIVATE:
        assert w not in blob, f"{w!r} leaked into a hub event"
        assert w not in logs, f"{w!r} leaked into the log"
        assert w not in agent, f"{w!r} reached the agent"
        assert w not in hot, f"{w!r} was fed back into the recognizer"


# ======================================================================== end to end (privacy)
async def test_privacy_boundary_whisper_end_to_end(wake):
    env, svc = wake, wake.svc
    await enable_wake(env)
    assert svc.wake.running and env.hub.state["wake"] == "waiting"
    assert all(c["private"] for c in env.whisper.calls)
    env.whisper.script = [
        ("my zucchini and quartz collection", None),                         # no wake word
        ("the lighthouse was closed Connor what time is it", None),         # wake mid-sentence
        ("marmalade on toast, Connor", None),                               # bare wake word
        ("set a timer for ten minutes", None),                              # the request
        ("trombone velvet again", None),                                    # back to waiting
    ]
    for i in range(5):
        prompt = svc.wake.gate.hold() if i == 3 else False
        await svc.wake._on_segment(seg_info(), None, prompt, time.perf_counter())
        await settle(2)
        if i == 2:
            assert env.hub.state["wake"] == "active" and env.hub.state["listening"]
    await settle()
    assert [t for t, _ in env.agent] == ["what time is it", "set a timer for ten minutes"]
    assert all(m["source"] == "wake" for _, m in env.agent)
    finals = [d["text"] for t, d in env.events if t == "stt.final"]
    assert finals == ["what time is it", "set a timer for ten minutes"]
    assert env.hub.state["wake"] == "waiting" and not env.hub.state["listening"]
    assert all(c["private"] for c in env.whisper.calls)
    assert_no_private(env)


async def wake_caption(env):
    from connor.caption import TranscriptCaption
    cap = TranscriptCaption(types.SimpleNamespace(hub=env.hub, settings=env.st, services={}))
    await cap.start()
    return cap


def caption_lines(env):
    return [d["text"] for t, d in env.events if t == "overlay.caption"]


async def test_the_caption_shows_nothing_before_the_wake_word(wake):
    """Not the words, and not that someone is talking: not one caption event until the wake."""
    env, svc = wake, wake.svc
    cap = await wake_caption(env)
    await enable_wake(env)
    env.whisper.script = [
        ("my zucchini and quartz collection", None),                         # no wake word
        ("the lighthouse was closed Connor what time is it", None),          # wake mid-sentence
        ("trombone velvet again", None),                                     # back to waiting
    ]
    cb = svc.wake.listener.cb
    cb.on_hearing(True)
    await settle(3)
    cb.on_hearing(False)
    await svc.wake._on_segment(seg_info(), None, False, time.perf_counter())
    await settle(3)
    assert cap.idle and not any(t.startswith("overlay.caption") for t, _ in env.events)
    await svc.wake._on_segment(seg_info(), None, False, time.perf_counter())
    await settle(3)
    assert caption_lines(env) == ["what time is it"]
    await svc.wake._on_segment(seg_info(), None, False, time.perf_counter())
    await settle(3)
    assert caption_lines(env) == ["what time is it"]
    assert_no_private(env)
    await cap.stop()


async def test_the_caption_shows_only_the_tail_of_a_streaming_engine(wake):
    env, svc = wake, wake.svc
    cap = await wake_caption(env)
    await enable_wake(env)
    for text, final in (("the quartz", False), ("the quartz clock is velvet", False)):
        await svc.ingest_transcript(text, final, "browser")
    await settle(3)
    assert not any(t.startswith("overlay.caption") for t, _ in env.events)
    await svc.ingest_transcript("the quartz clock is velvet Connor", False, "browser")
    await svc.ingest_transcript("the quartz clock is velvet Connor play", False, "browser")
    await svc.ingest_transcript("the quartz clock is velvet Connor play some jazz", True, "browser")
    await settle()
    assert caption_lines(env)[-1] == "play some jazz"
    assert not any(w in " ".join(caption_lines(env)).lower() for w in PRIVATE)
    await svc.ingest_transcript("lighthouse marmalade", True, "browser")
    await settle()
    assert_no_private(env)
    await cap.stop()


async def test_a_partial_that_slips_through_while_waiting_still_does_not_show(wake):
    """The boundary is upstream; this is the caption's own check, in case a path ever misses it."""
    env, svc = wake, wake.svc
    cap = await wake_caption(env)
    await enable_wake(env)
    assert env.hub.state["wake"] == "waiting"
    await env.hub.emit("stt.partial", {"text": "not for the caption"})
    await settle(3)
    assert cap.idle and not caption_lines(env)
    await cap.stop()


async def test_a_bare_wake_word_with_no_request_closes_the_caption_quietly(wake, monkeypatch):
    env, svc = wake, wake.svc
    monkeypatch.setattr(tuning, "WAKE_FOLLOW_S", 1.0)
    await settle(3)
    cap = await wake_caption(env)
    await enable_wake(env)
    env.whisper.script = [("Connor", None)]
    await svc.wake._on_segment(seg_info(), None, False, time.perf_counter())
    await settle(3)
    assert caption_lines(env) == ["Listening"]                       # activated: the marker
    for _ in range(300):
        if env.hub.state["wake"] == "waiting":
            break
        await asyncio.sleep(0.01)
    await settle(3)
    assert [t for t, _ in env.events if t.startswith("overlay.caption")][-1] == "overlay.caption.hide"
    assert cap.idle and len(caption_lines(env)) == 1
    await cap.stop()


async def test_a_request_heard_as_nothing_keeps_the_window_and_then_closes_it(wake, monkeypatch):
    env, svc = wake, wake.svc
    monkeypatch.setattr(tuning, "WAKE_FOLLOW_S", 1.0)
    await settle(3)
    await enable_wake(env)
    env.whisper.script = [("Connor", None), ("", None)]
    await svc.wake._on_segment(seg_info(), None, False, time.perf_counter())
    await settle(3)
    assert env.hub.state["wake"] == "active"
    await svc.wake._on_segment(seg_info(), None, svc.wake.gate.hold(), time.perf_counter())
    await settle(3)
    assert svc.wake.gate.armed                                        # noise: the request can still come
    for _ in range(300):
        if env.hub.state["wake"] == "waiting":
            break
        await asyncio.sleep(0.01)
    assert env.hub.state["wake"] == "waiting" and not env.hub.state["listening"] and not env.agent


async def test_hearing_never_reported_while_waiting(wake):
    env, svc = wake, wake.svc
    await enable_wake(env)
    cb = svc.wake.listener.cb
    cb.on_hearing(True)
    await settle(3)
    assert not env.hub.state.get("hearing")
    assert not any(t == "state" and d.get("hearing") for t, d in env.events)
    svc.wake.gate.arm()
    cb.on_hearing(True)
    await settle(3)
    assert env.hub.state.get("hearing")
    # waiting -> nothing about pre-wake speech: soft confirmations are not held up
    svc.wake.gate.reset()
    cb.on_hearing(False)
    await settle(3)
    assert not env.hub.user_talking()


async def test_streaming_engine_hook_gates_partials_and_finals(wake):
    env, svc = wake, wake.svc
    await enable_wake(env)
    await svc.ingest_transcript("the quartz", False, "browser")
    await svc.ingest_transcript("the quartz clock is velvet", False, "browser")
    await svc.ingest_transcript("the quartz clock is velvet Connor", False, "browser")
    assert env.hub.state["wake"] == "active"
    await svc.ingest_transcript("the quartz clock is velvet Connor play", False, "browser")
    await svc.ingest_transcript("the quartz clock is velvet Connor play some jazz", True, "browser")
    await settle()
    partials = [d["text"] for t, d in env.events if t == "stt.partial"]
    assert partials == ["play"]
    assert [t for t, _ in env.agent] == ["play some jazz"] and env.agent[0][1]["engine"] == "browser"
    await svc.ingest_transcript("lighthouse marmalade", True, "browser")
    await settle()
    assert len(env.agent) == 1
    assert_no_private(env)


async def test_talk_button_activates_without_wake_word(wake):
    env, svc = wake, wake.svc
    await enable_wake(env)
    svc.talk_pressed()
    await settle()
    assert svc.wake.gate.armed and env.hub.state["wake"] == "active"
    env.whisper.script = [("open the calendar", None)]
    await svc.wake._on_segment(seg_info(), None, svc.wake.gate.hold(), time.perf_counter())
    await settle()
    assert [t for t, _ in env.agent] == ["open the calendar"]
    svc.ptt_start()                                                   # raw PTT is ignored: mic already open
    await settle(3)
    assert svc._ptt is None


async def test_blocked_with_azure_engine_and_recovers(wake):
    env, svc = wake, wake.svc
    env.st.update({"stt": {"engine": "azure"}})
    await settle(3)
    await enable_wake(env)
    assert not svc.wake.running and env.hub.state["wake"] == "blocked"
    notes = [d for t, d in env.events if t == "notify"]
    assert notes and "bill every second" in notes[-1]["text"]
    assert env.hub.state["wake_note"] == notes[-1]["text"]           # what the Voice tab shows
    assert not FakeMic.made                                          # the mic never opened
    assert "Azure" in env.hub.handlers["wake.status"]({}, None)["blocked"]
    env.st.update({"stt": {"engine": "whisper"}})
    for _ in range(100):
        if svc.wake.running:
            break
        await asyncio.sleep(0.01)
    assert svc.wake.running and env.hub.state["wake"] == "waiting"
    env.st.update({"hotkeys": {"talk_mode": "hold"}})
    for _ in range(100):
        if not svc.wake.running and env.hub.state["wake"] == "off":
            break
        await asyncio.sleep(0.01)
    assert not svc.wake.running and env.hub.state["wake"] == "off" and FakeMic.made[-1].stopped


# ======================================================================== Azure hybrid
def marker_audio(seconds: float) -> np.ndarray:
    n = int(seconds * SR)
    return (np.arange(n, dtype=np.float64) / n).astype(np.float32)


def sample_index(a: np.ndarray, value: float, n: int) -> int:
    return int(round(float(value) * n))


async def azure_on(env):
    env.monkeypatch.setattr(env.azure, "have_creds", lambda: True)
    await enable_wake(env, wake_prompt_engine="azure")


async def test_azure_gets_only_audio_after_the_wake_word(wake):
    env, svc = wake, wake.svc
    await azure_on(env)
    prepared = FakeAzure.instances[0]
    assert prepared.prepared and not prepared.started and not prepared.pushed   # ready, no session yet
    audio = marker_audio(2.0)
    words = [(" The", 0.0, 0.2), (" quartz", 0.2, 0.5), (" clock", 0.5, 0.8), (" Connor,", 0.8, 1.1),
             (" what", 1.3, 1.5), (" time", 1.5, 1.8)]
    env.whisper.script = [("".join(w for w, _, _ in words).strip(), [(words[0][0].strip(), 0.0, 0.2)] + words[1:])]
    FakeAzure.script = ["what time is it"]
    await svc.wake._on_segment(seg_info(audio=audio), None, False, time.perf_counter())
    await settle()
    used = [a for a in FakeAzure.instances if a.pushed]
    assert len(used) == 1 and used[0].started
    pushed = used[0].audio
    first = sample_index(audio, pushed[0], len(audio))
    assert first >= int(1.1 * SR)                                     # at/after the end of the wake word
    assert np.array_equal(pushed, audio[first:])                      # exactly the rest of the segment
    assert env.whisper.calls[-1]["words"]                             # timestamps requested for the cut
    assert [t for t, _ in env.agent] == ["what time is it"] and env.agent[0][1]["engine"] == "azure"
    usage = [d for t, d in env.events if t == "stt.usage"]
    assert usage and usage[-1]["azure_seconds_session"] == pytest.approx(len(pushed) / SR, abs=0.1)
    assert_no_private(env)


async def test_follow_up_request_streamed_live_to_azure(wake):
    env, svc = wake, wake.svc
    await azure_on(env)
    env.whisper.script = [("velvet curtains Connor", [("velvet", 0.0, 0.3), (" curtains", 0.3, 0.7),
                                                      (" Connor", 0.7, 1.0)])]
    await svc.wake._on_segment(seg_info(audio=marker_audio(1.2)), None, False, time.perf_counter())
    await settle()
    assert svc.wake.gate.armed and not [a for a in FakeAzure.instances if a.pushed]   # bare wake: nothing sent
    cb = svc.wake.listener.cb
    pre, rest = marker_audio(0.3), marker_audio(1.0) * 0.5
    FakeAzure.script = ["turn on the lamp"]
    cb.on_segment_start(pre, False)
    cb.on_segment_audio(rest)
    live = [a for a in FakeAzure.instances if a.pushed][0]
    live.on_partial("turn on")
    await settle(5)
    assert [d["text"] for t, d in env.events if t == "stt.partial"] == ["turn on"]
    cb.on_utterance(seg_info(audio=np.concatenate([pre, rest])))
    await settle()
    assert np.array_equal(live.audio, np.concatenate([pre, rest]))
    assert [t for t, _ in env.agent] == ["turn on the lamp"]
    assert_no_private(env)


async def test_azure_failure_falls_back_to_local_text_with_one_notice(wake):
    env, svc = wake, wake.svc
    await azure_on(env)
    words = [("Connor,", 0.0, 0.4), (" what", 0.6, 0.8), (" time", 0.8, 1.0)]
    for _ in range(2):
        env.whisper.script = [("Connor, what time", words)]
        FakeAzure.script = [RuntimeError("quota exceeded")]
        await svc.wake._on_segment(seg_info(audio=marker_audio(1.2)), None, False, time.perf_counter())
        await settle()
    assert [t for t, _ in env.agent] == ["what time", "what time"]
    assert all(m["engine"] == "whisper" for _, m in env.agent)
    notes = [d for t, d in env.events if t == "notify" and "Azure unavailable" in d["title"]]
    assert len(notes) == 1


async def test_no_azure_key_uses_the_local_engine(wake):
    env, svc = wake, wake.svc
    await enable_wake(env, wake_prompt_engine="azure")                # have_creds is False
    assert svc.wake.prompt_engine() == "same"
    env.whisper.script = [("Connor what time is it", None)]
    await svc.wake._on_segment(seg_info(), None, False, time.perf_counter())
    await settle()
    assert [t for t, _ in env.agent] == ["what time is it"] and not FakeAzure.instances
    assert not env.whisper.calls[-1]["words"]


async def test_streaming_engine_with_azure_follow_up_no_double_delivery(wake):
    env, svc = wake, wake.svc
    await azure_on(env)
    await svc.ingest_transcript("quartz Connor", True, "browser")       # bare wake -> Azure capture
    await settle()
    cap = svc.wake._capture
    assert cap is not None and env.hub.state["wake"] == "active"
    # the browser engine also recognises the follow-up; Azure owns the request
    FakeAzure.script = ["what's on my calendar"]
    cap.cb.on_segment_start(marker_audio(0.3), False)
    await svc.ingest_transcript("what's on my calender", True, "browser")
    cap.cb.on_utterance(seg_info())
    await settle(60)
    assert [t for t, _ in env.agent] == ["what's on my calendar"] and env.agent[0][1]["engine"] == "azure"
    # one breath: the browser text is complete -> used directly, Azure capture dropped
    await svc.ingest_transcript("velvet Connor", False, "browser")
    await svc.ingest_transcript("velvet Connor stop the music", True, "browser")
    await settle(30)
    assert [t for t, _ in env.agent][-1] == "stop the music" and svc.wake._capture is None
    assert_no_private(env)


# ======================================================================== device refresh
async def test_device_refresh_reopens_streams_and_keeps_selection(wake, monkeypatch):
    from connor.voice import service as vs
    env, svc = wake, wake.svc
    env.st.update({"stt": {"input_device": "USB Mic"}, "tts": {"output_device": "Desk Speakers"}})
    await enable_wake(env)
    calls = {"reinit": 0}

    def fake_reinit():
        calls["reinit"] += 1
        return True
    monkeypatch.setattr(vs, "reinit_portaudio", fake_reinit)
    monkeypatch.setattr(vs, "list_devices", lambda: {"inputs": [{"name": "USB Mic", "default": False},
                                                                  {"name": "New Headset", "default": False}],
                                                       "outputs": [{"name": "Desk Speakers", "default": True}]})
    monkeypatch.setattr(vs, "endpoint_signature", lambda: (("USB Mic", "New Headset"), ("Desk Speakers",)))
    old_mic = svc.wake.listener.mic
    r = await env.hub.handlers["voice.devices.refresh"]({}, None)
    assert r["refreshed"] and calls["reinit"] == 1
    assert old_mic.stopped and svc.wake.listener.mic is not old_mic and svc.wake.listener.mic.started
    assert r["selected"] == {"input": "USB Mic", "output": "Desk Speakers"}
    assert any(t == "audio.devices.changed" and "New Headset" in json.dumps(d) for t, d in env.events)
    assert env.hub.state["wake"] == "waiting"


async def test_device_refresh_deferred_while_busy_and_hotplug_check(wake, monkeypatch):
    from connor.voice import service as vs
    env, svc = wake, wake.svc
    calls = {"reinit": 0}
    monkeypatch.setattr(vs, "reinit_portaudio", lambda: calls.__setitem__("reinit", calls["reinit"] + 1) or True)
    monkeypatch.setattr(vs, "list_devices", lambda: {"inputs": [], "outputs": []})
    svc.player._queued = 480                                          # Connor is speaking
    r = await env.hub.handlers["voice.devices.refresh"]({}, None)
    assert r["deferred"] and "speaking" in r["reason"] and calls["reinit"] == 0
    svc.player._queued = 0
    sig = {"v": (("Mic A",), ("Spk",))}
    monkeypatch.setattr(vs, "endpoint_signature", lambda: sig["v"])
    assert (await env.hub.handlers["voice.devices.check"]({}, None))["changed"] is False   # baseline
    assert (await env.hub.handlers["voice.devices.check"]({}, None))["changed"] is False
    sig["v"] = (("Mic A", "Mic B"), ("Spk",))                          # a mic was plugged in
    r = await env.hub.handlers["voice.devices.check"]({}, None)
    assert r["changed"] and r["refreshed"] and calls["reinit"] == 1
    assert (await env.hub.handlers["voice.devices.check"]({}, None))["changed"] is False
