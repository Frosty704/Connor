"""Custom words: collection, Azure phrase lists on every recognizer, Whisper hotwords,
post-correction (and no false positives)."""
import asyncio
import types

import numpy as np
import pytest

from connor.config import Settings, SettingsStore
from connor.hub import Hub
from connor.voice import vocab
from connor.voice.stt_whisper import is_hotword_echo
from connor.voice.vocab import PostCorrector, collect_words, whisper_hotwords


def settings(**stt):
    s = Settings.model_validate({
        "general": {"user_name": "Sam", "assistant_name": "Connor"},
        "stt": stt})
    return s


# names a running module contributes (e.g. the Discord module: friends + aliases)
FRIENDS = ["quillfeather", "Quill", "deydey", "Dey", "DeyDey"]


# ---------------------------------------------------------------- collection
def test_collect_custom_first_then_auto_deduped():
    s = settings(custom_words=["DeyDey", " Aoife ", "", "aoife", "Torvald"])
    assert collect_words(s, names=FRIENDS) == ["DeyDey", "Aoife", "Torvald", "Sam", "Connor", "quillfeather", "Quill",
                                               "Dey"]


def test_auto_words_can_be_disabled():
    s = settings(custom_words=["Torvald"], custom_words_auto=False)
    assert collect_words(s, names=FRIENDS) == ["Torvald"]


def test_app_words_follow_names_and_are_capped():
    s = settings(custom_words=["Torvald"])
    apps = ["Calculator", "Sam", "Paint", "ab", ""] + [f"Game {i}" for i in range(200)]
    words = collect_words(s, apps, names=FRIENDS)
    # custom first, then people's names, then apps (deduped, too-short dropped)
    assert words[:9] == ["Torvald", "Sam", "Connor", "quillfeather", "Quill", "deydey", "Dey", "Calculator", "Paint"]
    assert "ab" not in words and words.count("Sam") == 1
    app_part = words[7:]
    assert len(app_part) == vocab.APP_WORDS_MAX
    assert collect_words(settings(custom_words_auto=False), apps) == []    # auto off -> no apps either


async def test_app_words_never_feed_post_correction(svc, monkeypatch):
    from connor import app_usage
    monkeypatch.setattr(app_usage, "frequent_names", lambda limit=50, now=None: ["Notepad", "Calculator"])
    svc._app_words = (0.0, [])
    assert "Notepad" in svc.vocab_words() and "Calculator" in svc.vocab_words()
    assert svc.post_correct("Stream this video") == "Stream this video"
    r = svc.hub.handlers["stt.words"]({}, None)
    assert r["apps"] == ["Notepad", "Calculator"] and "Calculator" in r["words"]


def test_hotwords_budget():
    hw = whisper_hotwords([f"Name{i:03d}" for i in range(200)])
    assert hw.startswith("Name000, Name001") and len(hw) <= vocab.HOTWORDS_MAX_CHARS
    assert whisper_hotwords([]) is None


# ---------------------------------------------------------------- Azure phrase list (fake SDK objects)
class FakeGrammar:
    def __init__(self):
        self.phrases, self.cleared, self.weight = [], 0, None

    def clear(self):
        self.cleared += 1
        self.phrases = []

    def addPhrase(self, p):  # noqa: N802 - SDK name
        self.phrases.append(p)

    def setWeight(self, w):  # noqa: N802
        self.weight = w


@pytest.fixture
def grammars(monkeypatch):
    import azure.cognitiveservices.speech as speechsdk
    made = {}

    def from_recognizer(rec):
        return made.setdefault(id(rec), FakeGrammar())
    monkeypatch.setattr(speechsdk.PhraseListGrammar, "from_recognizer", staticmethod(from_recognizer))
    return made


class _Signal:
    def connect(self, fn):
        pass


class FakeRecognizer:
    instances = []

    def __init__(self, *a, **kw):
        self.kw = kw
        for ev in ("recognizing", "recognized", "canceled", "session_stopped", "session_started"):
            setattr(self, ev, _Signal())
        FakeRecognizer.instances.append(self)

    def start_continuous_recognition_async(self):
        return types.SimpleNamespace(get=lambda: None)

    def stop_continuous_recognition_async(self):
        return types.SimpleNamespace(get=lambda: None)


def test_apply_phrase_list_replaces_and_weights(grammars):
    rec = object()
    assert vocab.apply_phrase_list(rec, ["a1b2", "DeyDey"], weight=1.5) == 2
    assert vocab.apply_phrase_list(rec, ["quillfeather"]) == 1
    g = grammars[id(rec)]
    assert g.phrases == ["quillfeather"] and g.cleared == 2 and g.weight == 1.5


def test_apply_phrase_list_never_raises(monkeypatch):
    import azure.cognitiveservices.speech as speechsdk

    def boom(rec):
        raise RuntimeError("sdk says no")
    monkeypatch.setattr(speechsdk.PhraseListGrammar, "from_recognizer", staticmethod(boom))
    assert vocab.apply_phrase_list(object(), ["x"]) == 0


def test_stt_session_applies_phrase_list(monkeypatch, grammars):
    import azure.cognitiveservices.speech as speechsdk
    from connor.voice import azure_common, stt_azure
    monkeypatch.setattr(azure_common, "speech_config",
                        lambda **kw: speechsdk.SpeechConfig(subscription="k", region="westus"))
    monkeypatch.setattr(speechsdk, "SpeechRecognizer", FakeRecognizer)
    FakeRecognizer.instances = []
    sess = stt_azure.AzureSTTSession("en-US", phrases=["quillfeather", "DeyDey"])
    sess.start()
    rec = FakeRecognizer.instances[-1]
    assert grammars[id(rec)].phrases == ["quillfeather", "DeyDey"]
    sess.abort()


def test_interpreter_applies_and_updates_phrase_list(monkeypatch, grammars):
    import azure.cognitiveservices.speech as speechsdk
    from connor.modules.live_translation import interpreter
    from connor.voice import azure_common
    monkeypatch.setattr(azure_common, "creds", lambda: ("k", "westus"))
    monkeypatch.setattr(speechsdk.translation, "TranslationRecognizer", FakeRecognizer)

    class FakeStream:
        def __init__(self, target, on_chunk, rate=16000):
            self.device_label, self.kind = "Dev A", "loopback"

        def start(self):
            pass

        def stop(self):
            pass
    monkeypatch.setattr(interpreter, "DeviceStream", FakeStream)
    FakeRecognizer.instances = []
    it = interpreter.Interpreter(lambda d: None, lambda m: None, phrases=["Torvald"])
    it.start(("loopback", None), "ja", "en")
    rec = FakeRecognizer.instances[-1]
    assert grammars[id(rec)].phrases == ["Torvald"]
    it.update_phrases(["Torvald", "Aoife"])
    assert grammars[id(rec)].phrases == ["Torvald", "Aoife"]
    it.stop()


# ---------------------------------------------------------------- service: whisper hotwords + correction
class FakeCore:
    def __init__(self, hub_, st):
        self.hub, self.settings, self.http = hub_, st, None
        self.services, self.service_errors = {}, {}


class FakeWhisper:
    ready = True

    def __init__(self, text):
        self.text, self.calls = text, []

    def transcribe(self, audio, language=None, hotwords=None):
        self.calls.append(hotwords)
        return types.SimpleNamespace(text=self.text, dropped="", audio_s=1.0, speech_s=1.0, ms=5)


@pytest.fixture
async def svc(monkeypatch, tmp_path):
    from connor import paths, secrets
    from connor.voice import service as vs
    monkeypatch.setattr(secrets, "get", lambda name: None)
    monkeypatch.setattr(paths, "CACHE", tmp_path / "cache")
    h = Hub()
    h.bind_loop(asyncio.get_running_loop())
    st = SettingsStore(tmp_path / "settings.json")
    st.update({"general": {"sound_effects": False, "user_name": "Sam"},
               "stt": {"custom_words": ["Aoife"]}})
    core = FakeCore(h, st)
    # the running modules' words (as the module manager would report them for the Discord module)
    core.modules = types.SimpleNamespace(vocab_words=lambda: ["quillfeather", "DeyDey", "Dey"], vocab_bias=lambda: [])
    s = vs.create(core)
    s.hotkeys.start = lambda b: None
    s._start_whisper_load = lambda: None
    await s.start()
    yield s
    await s.stop()


async def test_whisper_gets_hotwords_and_text_is_corrected(svc):
    fw = FakeWhisper("tell quill feather and day day hi")
    svc.whisper = fw

    async def ensure():
        return fw
    svc._ensure_whisper = ensure
    text, engine = await svc._transcribe("whisper", np.zeros(16000, np.float32))
    assert engine == "whisper" and text == "tell quillfeather and DeyDey hi"
    assert "Aoife" in fw.calls[-1] and "quillfeather" in fw.calls[-1] and "Sam" in fw.calls[-1]


async def test_stt_words_command(svc):
    r = svc.hub.handlers["stt.words"]({}, None)
    assert r["custom"] == ["Aoife"] and "quillfeather" in r["auto"] and "Dey" in r["auto"]
    assert r["words"][0] == "Aoife" and r["auto_enabled"]
    svc.core.settings.update({"stt": {"custom_words_auto": False}})
    assert svc.hub.handlers["stt.words"]({}, None)["words"] == ["Aoife"]


async def test_custom_word_edit_does_not_restart_listening(svc):
    class FakeMic:
        def __init__(self, feed):
            self.stopped = False

        def start(self):
            pass

        def stop(self):
            self.stopped = True
    svc.mic_factory = FakeMic
    svc.listen_start()
    for _ in range(100):
        if svc.listener is not None:
            break
        await asyncio.sleep(0.01)
    lst = svc.listener
    svc.core.settings.update({"stt": {"custom_words": ["Aoife", "Torvald"]}})
    await asyncio.sleep(0.2)
    assert svc.listener is lst and not lst.mic.stopped
    svc.core.settings.update({"stt": {"endpoint_silence_ms": 900}})      # this one does
    for _ in range(100):
        if svc.listener is not None and svc.listener is not lst:
            break
        await asyncio.sleep(0.01)
    assert svc.listener is not lst


# ---------------------------------------------------------------- post-correction
WORDS = ["quillfeather", "DeyDey", "Sam", "Connor", "Quill", "Dey", "Torvald", "Aoife"]


@pytest.mark.parametrize("heard, want", [
    ("Send a message to quill feather saying hi", "Send a message to quillfeather saying hi"),
    ("tell day day I'm late", "tell DeyDey I'm late"),
    ("Tell Quilfeather I'm on", "Tell quillfeather I'm on"),
    ("Message Torvold now", "Message Torvald now"),
    ("Hey Conner, what's up?", "Hey Connor, what's up?"),
    ("Ask Deydey about the book.", "Ask DeyDey about the book."),
    ("ping quill-feather", "ping quillfeather"),
])
def test_corrects_near_misses(heard, want):
    assert PostCorrector(WORDS).correct(heard)[0] == want


@pytest.mark.parametrize("text", [
    "the frost was heavy this morning", "Sammy the snowman", "I may maybe go", "We may make it",
    "my mom made pasta", "pros and con or", "con man", "the viper is fast", "Call mom",
    "Open Spotify", "I made a fan", "That's a big fan base", "Connor set a timer", "Sam here",
    "may I ask something", "The Conference starts at noon", "Konnichiwa everyone",
])
def test_no_false_positives(text):
    out, repl = PostCorrector(WORDS).correct(text)
    assert out == text and repl == []


def test_correction_reports_replacements_and_short_words_ignored():
    pc = PostCorrector(["Al", "Bo", "quillfeather"])
    assert [t[0] for t in pc.targets] == ["quillfeather"]          # < 4 letters: never fuzzy-matched
    out, repl = pc.correct("quill feather and Al")
    assert out == "quillfeather and Al" and repl == [("quill feather", "quillfeather")]


def test_hotword_echo_filter():
    hw = "quillfeather, DeyDey, Sam"
    assert is_hotword_echo("Quillfeather, DeyDey.", hw, rms=0.001)
    assert not is_hotword_echo("Quillfeather, DeyDey.", hw, rms=0.1)          # loud = real speech
    assert not is_hotword_echo("tell quillfeather hi", hw, rms=0.001)
    assert not is_hotword_echo("anything", None, rms=0.0)
