"""WhisperEngine.transcribe options, the public Whisper accessor and the compute type migration.
A fake model: no GPU."""
from __future__ import annotations

import asyncio
import json
import types

import numpy as np
import pytest

from connor.config import STT, SettingsStore
from connor.hub import Hub
from connor.modules import migrate
from connor.voice import stt_whisper
from connor.voice.stt_whisper import DEFAULT_COMPUTE, WhisperEngine, is_hallucination

AUDIO = np.full(16000, 0.1, np.float32)


class Model:
    def __init__(self, text="hello there", ranked=None):
        self.text, self.ranked = text, ranked or []
        self.kw = {}
        self.detected = []

    def detect_language(self, audio=None, vad_filter=False):
        self.detected.append(vad_filter)
        return self.ranked[0][0], self.ranked[0][1], self.ranked

    def transcribe(self, audio, **kw):
        self.kw = kw
        seg = types.SimpleNamespace(text=self.text, no_speech_prob=0.0, words=[])
        info = types.SimpleNamespace(language=kw.get("language") or "en", duration_after_vad=1.0,
                                     all_language_probs=self.ranked if not kw.get("language") else None)
        return iter([seg]), info


def engine(model) -> WhisperEngine:
    e = WhisperEngine()
    e.model, e.device = model, "cuda/int8_float16"
    return e


def test_defaults_are_the_report_settings():
    assert DEFAULT_COMPUTE == "int8_float16" == WhisperEngine().compute_type          # on the GPU; no setting any more
    assert "whisper_compute_type" not in STT.model_fields
    assert STT().whisper_model == "large-v3-turbo" and stt_whisper.BEAM_SIZE == 1
    m = Model()
    engine(m).transcribe(AUDIO, "en")
    assert m.kw["repetition_penalty"] == 1.1 and m.kw["no_repeat_ngram_size"] == 3
    assert m.kw["vad_filter"] is True and m.kw["vad_parameters"] and m.kw["beam_size"] == 1


def test_options_turn_vad_and_the_guard_off():
    m = Model()
    engine(m).transcribe(AUDIO, "en", vad=False, repetition_guard=False)
    assert m.kw["vad_filter"] is False and m.kw["vad_parameters"] is None
    assert "repetition_penalty" not in m.kw and "no_repeat_ngram_size" not in m.kw


def test_allowed_languages_beat_a_better_open_guess():
    m = Model(ranked=[("ko", 0.7), ("ja", 0.2), ("en", 0.05)])
    r = engine(m).transcribe(AUDIO, languages=("en", "ja"))
    assert m.kw["language"] == "ja" and r.language == "ja"
    assert r.language_probs["ko"] == 0.7 and r.language_probs["en"] == 0.05


def test_one_allowed_language_needs_no_detection():
    m = Model(ranked=[("ko", 0.9)])
    r = engine(m).transcribe(AUDIO, languages=["ja", "ja"])
    assert m.kw["language"] == "ja" and not m.detected and r.language_probs is None


def test_an_explicit_language_wins():
    m = Model(ranked=[("ko", 0.9)])
    engine(m).transcribe(AUDIO, "en", languages=("ja", "ko"))
    assert m.kw["language"] == "en" and not m.detected


def test_open_detection_reports_probabilities():
    m = Model(ranked=[("en", 0.9), ("ja", 0.1)])
    r = engine(m).transcribe(AUDIO)
    assert m.kw["language"] is None and r.language_probs == {"en": 0.9, "ja": 0.1}


def test_language_probs_survive_a_dropped_line():
    m = Model(text="", ranked=[("en", 0.9), ("ja", 0.1)])
    r = engine(m).transcribe(AUDIO, languages=("en", "ja"))
    assert r.dropped == "empty" and r.language_probs == {"en": 0.9, "ja": 0.1}


def test_measured_speech_feeds_the_hallucination_check():
    """A Silero segment is padded, so Whisper alone would see over 0.6 s for this."""
    m = Model(text="thank you")
    assert engine(m).transcribe(AUDIO, "en", vad=False, speech_s=0.3).dropped == "hallucination"
    m = Model(text="thank you")
    assert engine(m).transcribe(AUDIO, "en", vad=False, speech_s=1.2).text == "thank you"


@pytest.mark.parametrize("text", ["マイク入ってないよ", "오늘 진짜 재밌었어", "Привет всем", "你好"])
def test_other_scripts_are_not_hallucinations(text):
    assert not is_hallucination(text, 0.1, 1.0)


@pytest.mark.parametrize("text", ["", "...", "♪♪", "   "])
def test_nothing_but_symbols_still_is(text):
    assert is_hallucination(text, 0.1, 1.0)


# ---------------------------------------------------------------- migration
def write(tmp_path, stt: dict) -> SettingsStore:
    """A file from before: every step of the earlier versions done, the two compute steps still to run."""
    p = tmp_path / "settings.json"
    done = [s for s in migrate.ALL_STEPS if s not in ("whisper_compute_int8", "ux3c_speech")]
    p.write_text(json.dumps({"stt": stt, "modules": {"migrated": done}}), encoding="utf-8")
    return SettingsStore(p)


@pytest.mark.parametrize("saved", ["float16", "int8", "float32", "int8_float16"])
def test_a_saved_compute_type_is_dropped_and_never_fails_the_file(tmp_path, saved):
    """Fixed now: int8_float16 on the GPU, int8 on the CPU (the CPU can't load the first, measured)."""
    st = write(tmp_path, {"whisper_compute_type": saved, "whisper_model": "small"})
    assert st.s.stt.whisper_model == "small" and not (tmp_path / "settings.bad.json").exists()
    assert "whisper_compute_type" not in json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))["stt"]
    assert {"whisper_compute_int8", "ux3c_speech"} <= set(st.s.modules.migrated)


def test_fresh_install_has_both_steps_done(tmp_path):
    st = SettingsStore(tmp_path / "settings.json")
    assert "whisper_compute_type" not in st.s.stt.model_dump()
    assert {"whisper_compute_int8", "ux3c_speech"} <= set(st.s.modules.migrated)


def test_the_compute_type_follows_the_device():
    assert WhisperEngine(device="cuda").compute_type == "int8_float16"
    assert WhisperEngine(device="cpu").compute_type == "int8"
    assert WhisperEngine(device="cpu", compute_type="int8_float16").compute_type == "int8"     # one the CPU can't load
    assert WhisperEngine(device="cpu", compute_type="float32").compute_type == "float32"
    assert WhisperEngine(device="cuda", compute_type="float16").compute_type == "float16"


def test_a_cpu_choice_loads_int8_and_a_cuda_failure_falls_back_to_the_cpu(monkeypatch, tmp_path):
    """The two things the cut rests on: the CPU is asked for int8 (int8_float16 raised ValueError there), and CUDA
    failing to load ends on the CPU with int8 instead of no speech recognition."""
    import sys
    calls = []

    class FakeModel:
        def __init__(self, name, device, compute_type, **kw):
            calls.append((device, compute_type))
            if device == "cuda":
                raise RuntimeError("cublas64_12.dll not found")

    monkeypatch.setitem(sys.modules, "faster_whisper", types.SimpleNamespace(WhisperModel=FakeModel))
    monkeypatch.setattr(stt_whisper.cuda_dlls, "setup", lambda: None)
    monkeypatch.setattr(WhisperEngine, "_warm", staticmethod(lambda m: None))
    gpu = WhisperEngine(device="cuda", download_root=tmp_path)
    gpu.load()
    assert calls == [("cuda", "int8_float16"), ("cpu", "int8")]
    assert gpu.device == "cpu/int8" and "CUDA unavailable" in gpu.error
    calls.clear()
    WhisperEngine(device="cpu", download_root=tmp_path).load()
    assert calls == [("cpu", "int8")]


# ---------------------------------------------------------------- the public accessor
class Engine:
    ready = True
    model_name, want_device, compute_type = "large-v3-turbo", "cuda", "int8_float16"

    def __init__(self):
        self.unloaded = 0

    def unload(self):
        self.unloaded += 1


class FakeCore:
    def __init__(self, hub_, st):
        self.hub, self.settings, self.http = hub_, st, None
        self.services, self.service_errors = {}, {}


@pytest.fixture
async def voice(monkeypatch, tmp_path):
    from connor import paths, secrets
    from connor.voice import service as vs
    monkeypatch.setattr(secrets, "get", lambda name: None)
    monkeypatch.setattr(paths, "CACHE", tmp_path / "cache")
    hub = Hub()
    hub.bind_loop(asyncio.get_running_loop())
    st = SettingsStore(tmp_path / "settings.json")
    st.update({"general": {"sound_effects": False}})
    s = vs.create(FakeCore(hub, st))
    s.hotkeys.start = lambda b: None
    s._start_whisper_load = lambda: None
    await s.start()
    yield s
    await s.stop()


async def test_a_holder_keeps_whisper_while_another_engine_is_selected(voice, monkeypatch):
    e = Engine()
    voice.whisper = e
    monkeypatch.setattr(voice, "_effective_engine", lambda: "azure")
    assert await voice.ensure_whisper("feature-a") is e
    await voice.ensure_whisper("feature-b")
    await voice.release_whisper("feature-a")
    assert e.unloaded == 0 and voice.whisper is e                       # feature-b still needs it
    await voice.release_whisper("feature-b")
    assert e.unloaded == 1 and voice.whisper is None


async def test_release_keeps_whisper_when_connor_itself_uses_it(voice, monkeypatch):
    e = Engine()
    voice.whisper = e
    monkeypatch.setattr(voice, "_effective_engine", lambda: "whisper")
    await voice.ensure_whisper("feature-a")
    await voice.release_whisper("feature-a")
    assert e.unloaded == 0 and voice.whisper is e


async def test_an_stt_change_does_not_unload_a_held_engine(voice, monkeypatch):
    e = Engine()
    voice.whisper = e
    await voice.ensure_whisper("feature-a")
    monkeypatch.setattr(voice, "_effective_engine", lambda: "azure")
    await voice._apply_settings({"stt"})
    assert e.unloaded == 0 and voice.whisper is e
    await voice.release_whisper("feature-a")
    voice.whisper = e2 = Engine()
    await voice._apply_settings({"stt"})
    assert e2.unloaded == 1 and voice.whisper is None                  # nobody holds it: the old behaviour


async def test_silero_cut_audio_skips_whisper_vad(voice):
    calls = []

    class W:
        ready = True

        def transcribe(self, audio, language=None, hotwords=None, vad=True, speech_s=None):
            calls.append((vad, speech_s))
            return types.SimpleNamespace(text="hello", dropped="", audio_s=1.0, speech_s=1.0, ms=5)

    async def ensure():
        return W()
    voice._ensure_whisper = ensure
    await voice._transcribe("whisper", AUDIO)                           # raw push-to-talk audio
    await voice._transcribe("whisper", AUDIO, speech_s=0.8)             # a Silero segment
    assert calls == [(True, None), (False, 0.8)]
