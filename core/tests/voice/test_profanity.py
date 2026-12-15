"""stt.profanity -> ProfanityOption on every Azure config (STT sessions + live translation)."""
import asyncio
import types

import azure.cognitiveservices.speech as speechsdk
import numpy as np
import pytest

from connor.config import Settings, SettingsStore
from connor.hub import Hub
from connor.voice import azure_common


class FakeConfig:
    def __init__(self, *a, **kw):
        self.kw, self.profanity, self.props = kw, None, {}
        self.speech_recognition_language = None
        self.targets = []

    def set_profanity(self, opt):
        self.profanity = opt

    def set_property(self, k, v):
        self.props[k] = v

    def add_target_language(self, t):
        self.targets.append(t)


class _Sig:
    def connect(self, fn):
        pass


class FakeRecognizer:
    def __init__(self, *a, **kw):
        for ev in ("recognizing", "recognized", "canceled", "session_stopped"):
            setattr(self, ev, _Sig())

    def start_continuous_recognition_async(self):
        return types.SimpleNamespace(get=lambda: None)

    def stop_continuous_recognition_async(self):
        return types.SimpleNamespace(get=lambda: None)


def test_default_is_masked():
    assert Settings().stt.profanity == "masked"


@pytest.mark.parametrize("mode, opt", [("masked", speechsdk.ProfanityOption.Masked),
                                       ("removed", speechsdk.ProfanityOption.Removed),
                                       ("raw", speechsdk.ProfanityOption.Raw),
                                       ("RAW", speechsdk.ProfanityOption.Raw),
                                       ("bogus", speechsdk.ProfanityOption.Masked),
                                       (None, speechsdk.ProfanityOption.Masked)])
def test_apply_profanity(mode, opt):
    cfg = FakeConfig()
    azure_common.apply_profanity(cfg, mode)
    assert cfg.profanity == opt


def test_apply_profanity_never_raises():
    class Broken:
        def set_profanity(self, o):
            raise RuntimeError("sdk")
    assert azure_common.apply_profanity(Broken(), "raw") == ""


def test_real_sdk_config_accepts_it():
    cfg = speechsdk.SpeechConfig(subscription="k", region="westus")
    assert azure_common.apply_profanity(cfg, "removed") == "Removed"


def test_stt_session_applies_profanity(monkeypatch):
    from connor.voice import stt_azure
    made = []
    monkeypatch.setattr(azure_common, "speech_config", lambda **kw: made.append(FakeConfig()) or made[-1])
    monkeypatch.setattr(speechsdk, "SpeechRecognizer", FakeRecognizer)
    s = stt_azure.AzureSTTSession("en-US", profanity="raw")
    s.start()
    assert made[-1].profanity == speechsdk.ProfanityOption.Raw
    s.abort()


@pytest.mark.parametrize("from_lang", ["ja-JP", "auto"])
def test_interpreter_applies_profanity(monkeypatch, from_lang):
    from connor.modules.live_translation import interpreter
    made = []

    def cfg_factory(*a, **kw):
        made.append(FakeConfig(*a, **kw))
        return made[-1]
    monkeypatch.setattr(azure_common, "creds", lambda: ("k", "westus"))
    monkeypatch.setattr(speechsdk.translation, "SpeechTranslationConfig", cfg_factory)
    monkeypatch.setattr(speechsdk.translation, "TranslationRecognizer", FakeRecognizer)

    class FakeStream:
        def __init__(self, *a, **kw):
            self.device_label, self.kind = "Dev", "loopback"

        def start(self):
            pass

        def stop(self):
            pass
    monkeypatch.setattr(interpreter, "DeviceStream", FakeStream)
    it = interpreter.Interpreter(lambda d: None, lambda m: None, profanity="removed")
    it.start(("loopback", None), from_lang, "en")
    assert made[-1].profanity == speechsdk.ProfanityOption.Removed and made[-1].targets == ["en"]
    it.stop()


class FakeCore:
    def __init__(self, hub_, st):
        self.hub, self.settings, self.http = hub_, st, None
        self.services, self.service_errors = {}, {}


async def test_service_passes_the_setting(monkeypatch, tmp_path):
    from connor import paths, secrets
    from connor.voice import service as vs
    from connor.voice import stt_azure
    monkeypatch.setattr(secrets, "get", lambda name: None)
    monkeypatch.setattr(paths, "CACHE", tmp_path / "cache")
    monkeypatch.setattr(azure_common, "have_creds", lambda: True)
    seen = []

    class RecSession:
        def __init__(self, language, on_partial=None, phrases=None, profanity="masked"):
            seen.append(profanity)
            self.error, self.seconds_pushed = None, 0.0

        def push(self, a):
            pass

        def start(self):
            pass

        def finish(self, timeout=6.0):
            return "hello"

        def abort(self):
            pass
    monkeypatch.setattr(stt_azure, "AzureSTTSession", RecSession)
    h = Hub()
    h.bind_loop(asyncio.get_running_loop())
    st = SettingsStore(tmp_path / "settings.json")
    st.update({"general": {"sound_effects": False}, "stt": {"engine": "azure", "profanity": "raw"}})
    svc = vs.create(FakeCore(h, st))
    svc.hotkeys.start = lambda b: None
    svc._start_whisper_load = lambda: None
    await svc.start()
    try:
        text, engine = await svc._transcribe("azure", np.zeros(16000, np.float32))
        assert engine == "azure" and seen == ["raw"]
        from connor.modules.live_translation.service import TranslationService
        lt = TranslationService(svc.core)
        assert lt._make_interpreter(lambda d: None, lambda m: None).profanity == "raw"
        st.update({"stt": {"profanity": "removed"}})                     # new sessions pick it up
        await svc._transcribe("azure", np.zeros(16000, np.float32))
        assert seen[-1] == "removed"
    finally:
        await svc.stop()
