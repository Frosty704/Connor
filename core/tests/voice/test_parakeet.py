"""Parakeet: token times to words, the engine contract, the model install, fallbacks to Whisper, the
wake gate, freeing the GPU, open_stt. Fakes only: a second native model must not load inside pytest,
and nothing here touches the network. The real engine is in tests/voice/parakeet_check.py."""
import asyncio
import hashlib
import io
import json
import logging
import re
import tarfile
import types
import typing

import numpy as np
import pytest

from connor import paths
from connor.config import LOCAL_ENGINES, SettingsStore, SttEngine
from connor.hub import Hub
from connor.voice import local_stt, parakeet_install as pi, stt_parakeet
from connor.voice.continuous import UtteranceInfo
from connor.voice.stt_parakeet import ParakeetEngine, WORD_END_PAD_S, is_english, words_from_tokens
from connor.voice.stt_whisper import Transcript, audio_cut_after
from connor.voice.vad import Segment
from connor.voice.wake_gate import WakeGate

SR = 16000
AUDIO = np.full(SR, 0.1, np.float32)
PRIVATE = "marmalade"            # said before the wake word: must never surface
TOKENS = [" C", "on", "n", "or", ",", " se", "nd", " a", " m", "ess", "age", "."]
TIMES = [0.64, 0.64, 0.72, 0.72, 1.12, 1.28, 1.36, 1.52, 1.6, 1.6, 1.6, 2.4]


# ------------------------------------------------------------------ token times -> words
def test_words_join_to_the_text_without_a_leading_space():
    words = words_from_tokens(TOKENS, TIMES)
    assert [w for w, _, _ in words] == ["Connor,", " send", " a", " message."]
    assert "".join(w for w, _, _ in words) == "".join(TOKENS).strip()


def test_a_word_ends_at_its_last_letter_not_at_late_punctuation():
    words = words_from_tokens(TOKENS, TIMES)
    assert words[0][1:] == (0.64, pytest.approx(0.72 + WORD_END_PAD_S))        # the comma came at 1.12
    assert words[-1][2] == pytest.approx(1.6 + WORD_END_PAD_S)                 # the full stop at 2.4


def test_a_word_without_letters_keeps_its_own_time():
    words = words_from_tokens([" hi", " -", " there"], [0.1, 0.5, 0.9])
    assert words[1] == (" -", 0.5, pytest.approx(0.5 + WORD_END_PAD_S))


@pytest.mark.parametrize("tokens, times", [([], []), (["a"], []), (["a", "b"], [0.1]), ([" "], [0.1])])
def test_no_usable_timing_means_no_words(tokens, times):
    assert words_from_tokens(tokens, times) is None


def test_the_cut_falls_after_the_wake_word_and_before_the_request():
    words = words_from_tokens(TOKENS, TIMES)
    out = WakeGate("Connor").feed("".join(w for w, _, _ in words), final=True)
    assert out.kind == "final" and out.text == "send a message."
    cut = audio_cut_after(words, out.wake_end)
    assert 0.72 * SR < cut < 1.28 * SR


@pytest.mark.parametrize("code, ok", [("en", True), ("en-GB", True), ("EN", True), ("ja", False), ("", False),
                                      (None, False), ("eng", False)])
def test_english_only(code, ok):
    assert is_english(code) is ok


# ------------------------------------------------------------------ the engine
class FakeResult:
    def __init__(self, tokens, times):
        self.text, self.tokens, self.timestamps = "".join(tokens), tokens, times


class FakeRecognizer:
    def __init__(self, tokens=TOKENS, times=TIMES):
        self.tokens, self.times = tokens, times
        self.streams = 0

    def create_stream(self):
        self.streams += 1
        return types.SimpleNamespace(accept_waveform=lambda sr, a: None, result=FakeResult(self.tokens, self.times))

    def decode_stream(self, s):
        pass


def engine(tmp_path, recognizer=None) -> ParakeetEngine:
    e = ParakeetEngine(3, tmp_path)
    e.recognizer = recognizer or FakeRecognizer()
    return e


def test_transcribe_returns_the_shared_transcript(tmp_path):
    r = engine(tmp_path).transcribe(AUDIO, speech_s=0.8)
    assert isinstance(r, Transcript)
    assert (r.text, r.language, r.device, r.dropped, r.audio_s, r.speech_s, r.words) == \
        ("Connor, send a message.", "en", "cpu/3", "", 1.0, 0.8, None)


def test_transcribe_with_words(tmp_path):
    r = engine(tmp_path).transcribe(AUDIO, private=True, words=True)
    assert "".join(w for w, _, _ in r.words) == r.text


def test_mismatched_timing_keeps_the_text(tmp_path):
    r = engine(tmp_path, FakeRecognizer(times=[0.1])).transcribe(AUDIO, words=True)
    assert r.text == "Connor, send a message." and r.words is None


def test_too_short_is_not_decoded(tmp_path):
    e = engine(tmp_path)
    assert e.transcribe(np.zeros(1000, np.float32)).dropped == "short"
    assert e.transcribe(AUDIO, speech_s=0.1).dropped == "short"
    assert e.recognizer.streams == 0


def test_nothing_heard_is_empty(tmp_path):
    r = engine(tmp_path, FakeRecognizer([], [])).transcribe(AUDIO, words=True)
    assert (r.text, r.dropped, r.words) == ("", "empty", None)


def test_decoding_after_unload_fails_clearly(tmp_path):
    e = engine(tmp_path)
    e.unload()
    assert not e.ready
    with pytest.raises(RuntimeError):
        e.transcribe(AUDIO)


def test_no_text_in_the_logs(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    engine(tmp_path).transcribe(AUDIO, words=True)
    assert "Connor" not in caplog.text


def test_load_uses_greedy_search_and_the_threads(tmp_path, monkeypatch):
    import sherpa_onnx
    seen = {}

    def from_transducer(**kw):
        seen.update(kw)
        return FakeRecognizer()
    monkeypatch.setattr(sherpa_onnx.OfflineRecognizer, "from_transducer", from_transducer)
    ParakeetEngine(4, tmp_path).load()
    assert (seen["decoding_method"], seen["model_type"], seen["num_threads"], seen["provider"]) == \
        ("greedy_search", "nemo_transducer", 4, "cpu")
    assert seen["encoder"].endswith(pi.ENCODER) and not seen.get("hotwords_file")


# ------------------------------------------------------------------ one list of engines
def test_the_renderer_lists_the_same_engines():
    text = (paths.APP / "renderer" / "stt_engines.js").read_text(encoding="utf-8")
    assert tuple(re.findall(r"\['(\w+)',", text)) == typing.get_args(SttEngine)
    assert set(LOCAL_ENGINES) <= set(typing.get_args(SttEngine))


def test_requirements_pin_the_runtime():
    assert "sherpa-onnx==2.0.1" in (paths.CORE / "requirements.txt").read_text(encoding="utf-8")


def test_whisper_stays_the_default():
    from connor.config import STT
    from connor.voice import tuning
    assert STT().engine == "whisper" and tuning.PARAKEET_THREADS == 4 and "parakeet_threads" not in STT.model_fields


# ------------------------------------------------------------------ the model install
def small_model(monkeypatch, tmp_path, bad=False):
    """A tiny archive with the same layout, plus entries that must never be written."""
    contents = {pi.ENCODER: b"enc", pi.DECODER: b"dec", pi.JOINER: b"join", pi.TOKENS: b"tok 0\n"}
    files = {n: (len(b), hashlib.sha256(b).hexdigest()) for n, b in contents.items()}
    archive = tmp_path / "model.tar.bz2"
    with tarfile.open(archive, "w:bz2") as t:
        for name, data in {**{f"{pi.MODEL_NAME}/{n}": b for n, b in contents.items()},
                           f"{pi.MODEL_NAME}/notes.md": b"extra", "../escape.txt": b"x",
                           f"{pi.MODEL_NAME}/../../escape2.txt": b"y"}.items():
            info = tarfile.TarInfo(name)
            data = b"bad" + data[3:] if bad and name.endswith(pi.ENCODER) else data
            info.size = len(data)
            t.addfile(info, io.BytesIO(data))
    raw = archive.read_bytes()
    monkeypatch.setattr(pi, "FILES", files)
    monkeypatch.setattr(pi, "ARCHIVE_SIZE", len(raw))
    monkeypatch.setattr(pi, "ARCHIVE_SHA256", hashlib.sha256(raw).hexdigest())
    fetched = []

    def fake_open(url, timeout=60):
        fetched.append(url)
        return io.BytesIO(raw)
    monkeypatch.setattr(pi, "_open", fake_open)
    return fetched


def where(tmp_path):
    return dict(models=tmp_path / "models", tools=tmp_path / "tools")


def test_install_verifies_and_takes_only_the_named_files(monkeypatch, tmp_path):
    fetched = small_model(monkeypatch, tmp_path)
    stages = []
    r = pi.install(progress=lambda d: stages.append(d["stage"]), **where(tmp_path))
    d = pi.model_dir(tmp_path / "models")
    assert r["ok"] and not r["skipped"] and pi.installed(tmp_path / "models")
    assert sorted(p.name for p in d.iterdir()) == sorted([*pi.FILES, ".installed"])
    assert fetched == [pi.ARCHIVE_URL] and stages[-1] == "done"
    assert not list(tmp_path.rglob("escape*")) and not (tmp_path / "tools" / "_downloads" / pi.ARCHIVE).exists()
    assert pi.install(**where(tmp_path))["skipped"] and len(fetched) == 1


def test_a_wrong_archive_is_refused_and_leaves_nothing(monkeypatch, tmp_path):
    small_model(monkeypatch, tmp_path)
    monkeypatch.setattr(pi, "ARCHIVE_SHA256", "0" * 64)
    with pytest.raises(pi.InstallError, match="checksum"):
        pi.install(**where(tmp_path))
    assert not pi.installed(tmp_path / "models") and not list((tmp_path / "models").rglob("*.onnx"))
    assert not list((tmp_path / "tools" / "_downloads").iterdir())


def test_a_changed_file_inside_a_good_archive_is_refused(monkeypatch, tmp_path):
    small_model(monkeypatch, tmp_path, bad=True)
    monkeypatch.setattr(pi, "FILES", {**pi.FILES, pi.ENCODER: (3, hashlib.sha256(b"enc").hexdigest())})
    with pytest.raises(pi.InstallError, match="checksum"):
        pi.install(**where(tmp_path))
    assert not pi.model_dir(tmp_path / "models").exists() and not list((tmp_path / "models").rglob("*.onnx"))


def test_install_from_a_folder_goes_through_the_same_checks(monkeypatch, tmp_path):
    small_model(monkeypatch, tmp_path)
    src = tmp_path / "src"
    src.mkdir()
    pi.unpack(tmp_path / "model.tar.bz2", src / "m")
    pi.install(source=src / "m", **where(tmp_path))
    assert pi.installed(tmp_path / "models")
    (src / "m" / pi.JOINER).write_bytes(b"nope")
    with pytest.raises(pi.InstallError):
        pi.install(force=True, source=src / "m", models=tmp_path / "other", tools=tmp_path / "tools")
    assert not pi.installed(tmp_path / "other")


def test_only_https_from_the_release_host(monkeypatch):
    for url in ("http://github.com/x", "https://example.com/x"):
        with pytest.raises(pi.InstallError):
            pi._open(url)


def test_no_room_no_write(monkeypatch, tmp_path):
    small_model(monkeypatch, tmp_path)
    monkeypatch.setattr(pi.shutil, "disk_usage", lambda p: types.SimpleNamespace(free=1000))
    with pytest.raises(pi.InstallError, match="disk space"):
        pi.install(**where(tmp_path))


def test_installed_needs_the_marker_and_the_sizes(monkeypatch, tmp_path):
    small_model(monkeypatch, tmp_path)
    pi.install(**where(tmp_path))
    d = pi.model_dir(tmp_path / "models")
    (d / pi.TOKENS).write_bytes(b"x")
    assert not pi.installed(tmp_path / "models")
    pi.install(force=True, **where(tmp_path))
    (d / ".installed").unlink()
    assert not pi.installed(tmp_path / "models")


# ------------------------------------------------------------------ the service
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


class FakeParakeet:
    """ParakeetEngine's surface, scripted."""
    threads = 4

    def __init__(self):
        self.ready = False
        self.loads = self.unloads = 0
        self.script, self.calls = [], []
        self.fail = None

    def load(self):
        self.loads += 1
        if self.fail:
            raise RuntimeError(self.fail)
        self.ready = True

    def unload(self):
        self.unloads += 1
        self.ready = False

    def transcribe(self, audio, *, private=False, words=False, speech_s=None):
        self.calls.append({"private": private, "words": words, "speech_s": speech_s})
        if self.fail:
            raise RuntimeError(self.fail)
        text, wl = self.script.pop(0) if self.script else ("", None)
        return Transcript(text, 5, 1.0, 1.0, "en", "cpu/4", "" if text else "empty", words=wl if words else None)


class FakeWhisper:
    ready = True
    model_name, want_device, compute_type = "large-v3-turbo", "cuda", "int8_float16"

    def __init__(self):
        self.text = ""
        self.calls = self.unloads = 0

    def unload(self):
        self.unloads += 1
        self.ready = False

    def transcribe(self, audio, language=None, hotwords=None, private=False, words=False, vad=True, speech_s=None):
        self.calls += 1
        return types.SimpleNamespace(text=self.text, words=None, dropped="", audio_s=1.0, speech_s=1.0, ms=5)


class FakeAzure:
    made: list = []

    def __init__(self, language, on_partial=None, phrases=None, profanity="masked"):
        self.pushed, self.on_partial, self.error = [], on_partial, None
        FakeAzure.made.append(self)

    def push(self, a):
        self.pushed.append(np.array(a, np.float32, copy=True))

    @property
    def seconds_pushed(self):
        return sum(len(p) for p in self.pushed) / SR

    def prepare(self):
        pass

    def start(self):
        pass

    def finish(self, timeout=6.0):
        return "the request from azure"

    def abort(self):
        pass


@pytest.fixture
async def make(monkeypatch, tmp_path, caplog):
    from connor import secrets
    from connor.voice import azure_common, service as vs, stt_azure
    monkeypatch.setattr(secrets, "get", lambda name: None)
    monkeypatch.setattr(paths, "CACHE", tmp_path / "cache")
    monkeypatch.setattr(stt_azure, "AzureSTTSession", FakeAzure)
    monkeypatch.setattr(azure_common, "have_creds", lambda: False)
    FakeAzure.made = []
    caplog.set_level(logging.DEBUG)
    made = []

    async def build(installed=True, **stt):
        monkeypatch.setattr(pi, "installed", lambda models=None: env.installed)
        h = Hub()
        h.bind_loop(asyncio.get_running_loop())
        events: list = []
        h.on_event(lambda t, d: events.append((t, json.loads(json.dumps(d, default=str)))))
        st = SettingsStore(tmp_path / "settings.json")
        st.update({"general": {"sound_effects": False}, "stt": {"engine": "parakeet", **stt}})
        svc = vs.create(FakeCore(h, st))
        svc.core.services["voice"] = svc
        svc.hotkeys.start = lambda b: None
        svc.mic_factory = FakeMic
        fp, fw = FakeParakeet(), FakeWhisper()
        monkeypatch.setattr(vs, "ParakeetEngine", lambda threads: fp)
        loads: list = []

        def load_whisper():
            loads.append(1)
            svc.whisper = fw
        svc._start_whisper_load = load_whisper
        agent: list = []

        async def on_utt(text, meta):
            agent.append((text, meta))
        svc.on_utterance(on_utt)
        env.__dict__.update(svc=svc, hub=h, st=st, events=events, parakeet=fp, whisper=fw, whisper_loads=loads,
                            agent=agent, caplog=caplog, installed=installed)
        await svc.start()
        made.append(svc)
        return env

    env = types.SimpleNamespace(installed=True)
    yield build
    for svc in made:
        await svc.stop()


async def settle(n=30):
    for _ in range(n):
        await asyncio.sleep(0)


async def loaded(env):
    """The load runs on a worker thread, so counting loop turns isn't enough."""
    task = env.svc._parakeet_task
    if task is not None:
        await asyncio.wait_for(asyncio.shield(task), 5)
    await settle()


def notices(env):
    return [d.get("title", "") for t, d in env.events if t == "notify"]


async def test_selected_and_installed_it_loads_instead_of_whisper(make):
    env = await make()
    await loaded(env)
    assert env.svc._effective_engine() == "parakeet"
    assert env.parakeet.loads == 1 and env.whisper_loads == [] and env.svc.whisper is None
    assert env.hub.state["stt_ready"] is True


async def test_not_installed_uses_whisper_with_a_notice(make):
    env = await make(installed=False)
    await settle()
    assert env.svc._effective_engine() == "whisper" and env.whisper_loads and env.parakeet.loads == 0
    await env.svc._engine_fallback_notice()
    assert notices(env) == ["Parakeet not installed - using Whisper"]


@pytest.mark.parametrize("language", ["ja", ""])
async def test_not_english_uses_whisper_with_a_notice(make, language):
    env = await make(language=language)
    await settle()
    assert env.svc._effective_engine() == "whisper" and env.parakeet.loads == 0
    await env.svc._engine_fallback_notice()
    assert notices(env) == ["Parakeet hears English only - using Whisper"]


async def test_the_owner_of_a_saved_whisper_setting_sees_no_change(make):
    env = await make(engine="whisper")
    await settle()
    assert env.svc._effective_engine() == "whisper" and env.parakeet.loads == 0
    await env.svc._engine_fallback_notice()
    assert notices(env) == []


async def test_transcribe_keeps_the_post_correction(make):
    env = await make(custom_words=["Quillfeather"], custom_words_auto=False)
    env.parakeet.script = [("message quill feather please", None)]
    text, used = await env.svc._transcribe("parakeet", AUDIO, speech_s=0.7)
    assert (text, used) == ("message Quillfeather please", "parakeet")
    assert env.parakeet.calls[-1]["speech_s"] == 0.7 and env.whisper.calls == 0


async def test_a_decode_failure_falls_back_to_whisper_with_a_notice(make):
    env = await make()
    await loaded(env)
    env.parakeet.fail = "native error"
    env.whisper.text = "from whisper"
    env.svc._start_whisper_load()
    text, used = await env.svc._transcribe("parakeet", AUDIO)
    assert (text, used) == ("from whisper", "whisper")
    assert env.svc._effective_engine() == "whisper"
    await settle()
    assert notices(env) == ["Parakeet failed - using Whisper"]


async def test_a_load_failure_falls_back_and_a_settings_change_tries_again(make):
    env = await make()
    await loaded(env)
    env.parakeet.fail = "no such file"
    env.parakeet.ready = False
    env.svc.parakeet = None
    env.svc._parakeet_task = None
    env.whisper.text = "from whisper"
    assert await env.svc._transcribe("parakeet", AUDIO) == ("from whisper", "whisper")
    assert env.svc.parakeet_ready() == (False, "no such file")
    assert env.svc.parakeet_status()["error"] == "no such file"
    env.parakeet.fail = None
    env.st.update({"stt": {"language": "en-GB"}})                 # a change to what Parakeet depends on tries it again
    await env.svc._apply_settings({"stt"})
    await loaded(env)
    assert env.svc.parakeet_ready() == (True, "") and env.svc._effective_engine() == "parakeet"


async def test_status_reports_sizes_and_what_holds_the_gpu(make):
    env = await make()
    await loaded(env)
    env.svc.whisper = env.whisper
    env.svc._whisper_users.add("feature")
    st = env.hub.handlers["parakeet.status"]({}, None)
    assert st["selected"] and st["active"] and st["loaded"] and st["english"] and st["installed"]
    assert (st["disk_mb"], st["gpu_mb"], st["threads"]) == (630, 0, 4)
    assert st["whisper_loaded"] and st["whisper_users"] == 1


# ------------------------------------------------------------------ freeing the GPU
async def test_switching_to_parakeet_frees_whisper(make):
    env = await make(engine="whisper")
    await settle()
    assert env.svc.whisper is env.whisper
    env.st.update({"stt": {"engine": "parakeet"}})
    await env.svc._apply_settings({"stt"})
    await loaded(env)
    assert env.whisper.unloads == 1 and env.svc.whisper is None and env.parakeet.loads == 1


async def test_a_load_in_progress_does_not_stay_on_the_gpu(make):
    env = await make(engine="whisper")
    await settle()
    gate = asyncio.Event()

    async def slow_load():
        await gate.wait()
    env.svc._whisper_task = asyncio.ensure_future(slow_load())
    env.st.update({"stt": {"engine": "parakeet"}})
    apply = asyncio.ensure_future(env.svc._apply_settings({"stt"}))
    await settle()
    assert env.whisper.unloads == 0 and not apply.done()
    gate.set()
    await apply
    assert env.whisper.unloads == 1 and env.svc.whisper is None


async def test_a_feature_still_holds_whisper_until_it_lets_go(make):
    env = await make(engine="whisper")
    await settle()
    await env.svc.ensure_whisper("feature")
    env.st.update({"stt": {"engine": "parakeet"}})
    await env.svc._apply_settings({"stt"})
    assert env.whisper.unloads == 0 and env.svc.whisper is env.whisper
    await env.svc.release_whisper("feature")
    assert env.whisper.unloads == 1 and env.svc.whisper is None


async def test_leaving_parakeet_unloads_it_unless_a_feature_holds_it(make):
    env = await make()
    await loaded(env)
    await env.svc.ensure_parakeet("feature")
    env.st.update({"stt": {"engine": "azure"}})
    await env.svc._apply_settings({"stt"})
    assert env.parakeet.unloads == 0 and env.svc.parakeet is not None
    await env.svc.release_parakeet("feature")
    assert env.parakeet.unloads == 1 and env.svc.parakeet is None


async def test_no_start_path_loads_whisper_while_parakeet_runs(make):
    env = await make()
    await settle()
    await env.svc._start_listener_locked("armed", False)
    await env.svc._close_listener_locked()
    await env.svc.wake.start(open_mic=False)
    await env.svc.wake.stop()
    assert env.whisper_loads == [] and env.svc.whisper is None


# ------------------------------------------------------------------ the wake gate
def segment(env, audio=AUDIO):
    seg = Segment(audio=audio, start_s=0.0, end_s=1.0, closed_s=1.2, speech_ms=900.0)
    return UtteranceInfo(seg, overlapped=False, barged=False, speech_after_ms=0.0, check_echo=False)


async def wake_env(make, **stt):
    env = await make(**stt)
    await env.svc.wake.start(open_mic=False)
    await settle()
    return env


async def test_wake_on_parakeet_is_private_and_gated(make):
    env = await wake_env(make)
    env.parakeet.script = [(f"the {PRIVATE} is ready", None), (f"the {PRIVATE} is ready Connor, what time is it", None)]
    for _ in range(2):
        await env.svc.wake._on_segment(segment(env), None, False, 0.0)
    await settle()
    assert [t for t, _ in env.agent] == ["what time is it"] and env.agent[0][1]["engine"] == "parakeet"
    assert all(c["private"] is True and c["speech_s"] == 0.9 for c in env.parakeet.calls)
    assert PRIVATE not in json.dumps(env.events) and PRIVATE not in env.caplog.text
    assert env.whisper.calls == 0
    await env.svc.wake.stop()


async def test_wake_is_allowed_on_parakeet(make):
    env = await wake_env(make)
    assert env.svc.wake.check_allowed() == "" and env.svc.wake.running and env.svc.wake.listener is not None
    await env.svc.wake.stop()


async def test_the_azure_hybrid_gets_only_audio_after_the_wake_word(make, monkeypatch):
    from connor.voice import azure_common
    monkeypatch.setattr(azure_common, "have_creds", lambda: True)
    env = await wake_env(make, wake_prompt_engine="azure")
    audio = np.arange(3 * SR, dtype=np.float32) / (3 * SR)
    text = f" {PRIVATE} Connor, what time is it"
    tokens = text.replace(" ", "\0 ").split("\0")[1:]
    times = [0.2, 0.9, 1.5, 1.7, 1.9, 2.1]
    env.parakeet.script = [(text.strip(), words_from_tokens(tokens, times))]
    await env.svc.wake._on_segment(segment(env, audio), None, False, 0.0)
    await settle()
    assert env.parakeet.calls[0]["words"] is True
    sent = [s for s in FakeAzure.made if s.pushed]
    assert len(sent) == 1
    first = sent[0].pushed[0][0] * (3 * SR)                 # the sample index where Azure's audio begins
    assert (0.9 + WORD_END_PAD_S) * SR <= first <= 1.5 * SR
    assert env.agent[0][0] == "the request from azure" and env.agent[0][1]["engine"] == "azure"
    await env.svc.wake.stop()


async def test_wake_falls_to_whisper_when_parakeet_stops_working(make):
    env = await wake_env(make)
    env.parakeet.fail = "native error"
    env.svc._start_whisper_load()
    env.whisper.text = "Connor, what time is it"
    await env.svc.wake._on_segment(segment(env), None, False, 0.0)
    await settle()
    assert env.agent[0][0] == "what time is it" and env.agent[0][1]["engine"] == "whisper"
    await env.svc.wake.stop()


# ------------------------------------------------------------------ open_stt, for features
def open_for(env, **kw):
    return local_stt.open_stt(env.svc.core, **kw)


async def test_open_stt_follows_connor_for_known_english(make):
    env = await make()
    assert open_for(env, language="en").id == "parakeet"


@pytest.mark.parametrize("language", ["ja", ""])
async def test_open_stt_is_whisper_for_anything_else(make, language):
    env = await make()
    assert open_for(env, language=language).id == "whisper"


async def test_open_stt_without_parakeet_is_whisper(make):
    env = await make(installed=False)
    assert open_for(env, language="en").id == "whisper" and open_for(env, engine="parakeet", language="en").id == "whisper"


async def test_open_stt_can_ask_for_an_engine(make):
    env = await make(engine="whisper")
    assert open_for(env, language="en").id == "whisper"
    assert open_for(env, engine="parakeet", language="en").id == "parakeet"


async def test_parakeet_stt_holds_the_engine_and_refuses_other_languages(make):
    env = await make(engine="whisper")
    await settle()
    stt = open_for(env, engine="parakeet", language="en")
    assert isinstance(stt, local_stt.SpeechToText) and stt.ready() == (True, "")
    await asyncio.to_thread(stt.load)
    assert env.parakeet.ready and env.svc._parakeet_users
    env.parakeet.script = [("hello there", None)]
    r = await asyncio.to_thread(stt.transcribe, AUDIO, language="en", speech_s=0.5)
    assert r.text == "hello there" and env.parakeet.calls[-1]["private"] is True
    with pytest.raises(RuntimeError):
        await asyncio.to_thread(stt.transcribe, AUDIO, language="ja")
    await asyncio.to_thread(stt.close)
    assert not env.svc._parakeet_users and env.parakeet.unloads == 1
