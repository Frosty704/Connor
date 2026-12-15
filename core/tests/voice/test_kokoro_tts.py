"""The Kokoro provider against a stand-in for kokoro-onnx (no package, no model): lazy loading, one synthesis
call per sentence on a worker thread, speed and voice choice, clean errors, idle unload."""
import asyncio
import sys
import threading
import time

import numpy as np
import pytest

from connor.voice import kokoro_install as kk, tts_kokoro
from connor.voice.player import Player
from connor.voice.speech import SpeechEngine
from connor.voice.tts_base import TTSError, TTSOptions
from connor.voice.tts_kokoro import KokoroTTS, speed_for, to_pcm16, voice_info

VOICES = ["af_heart", "af_bella", "am_adam", "bf_emma", "ef_dora", "jf_alpha", "zf_xiaobei", "xx_odd"]


class FakeKokoro:
    """What kokoro_onnx.Kokoro does for the provider: get_voices() and create() -> (float32 samples, 24000)."""
    instances: list = []

    def __init__(self, model, voices, seconds=0.5, delay=0.0, fail=None):
        self.model, self.voices_path = model, voices
        self.seconds, self.delay, self.fail = seconds, delay, fail
        self.calls: list[dict] = []
        FakeKokoro.instances.append(self)

    def get_voices(self):
        return sorted(VOICES)

    def create(self, text, voice, speed=1.0, lang="en-us", **kw):
        self.calls.append({"text": text, "voice": voice, "speed": speed, "lang": lang,
                           "thread": threading.get_ident()})
        if self.delay:
            time.sleep(self.delay)
        if self.fail:
            raise self.fail
        return np.full(int(24000 * self.seconds), 0.25, dtype=np.float32), 24000


@pytest.fixture
def installed(monkeypatch, tmp_path):
    """models\\kokoro\\ with the marker and right-sized files, the packages 'there'."""
    monkeypatch.setattr(kk, "SIZES", {kk.MODEL: 8, kk.VOICES: 6})
    d = kk.model_dir(tmp_path)
    d.mkdir(parents=True)
    (d / kk.MODEL).write_bytes(b"m" * 8)
    (d / kk.VOICES).write_bytes(b"v" * 6)
    (d / ".installed").write_text("{}")
    monkeypatch.setattr(kk, "package_installed", lambda: True)
    FakeKokoro.instances = []
    return tmp_path


def make(models, **kw):
    made = []

    def factory(model, voices):
        k = FakeKokoro(model, voices, **kw)
        made.append(k)
        return k
    return KokoroTTS(models=models, factory=factory), made


async def collect(p, text, voice="af_heart", rate="+0%"):
    return [c async for c in p.synthesize_stream(text, voice, TTSOptions(rate=rate))]


# ------------------------------------------------------------------ not installed
async def test_not_installed_is_unavailable_with_a_plain_reason_and_loads_nothing(tmp_path):
    p, made = make(tmp_path)
    assert not p.available() and "Install it in the Voice tab" in p.unavailable_reason
    assert ".onnx" not in p.unavailable_reason
    with pytest.raises(TTSError) as e:
        await collect(p, "Hello there.")
    assert e.value.kind == "config" and made == []
    assert "kokoro_onnx" not in sys.modules                         # the package is never imported until used
    with pytest.raises(TTSError, match="isn't installed"):
        await p.list_voices()


async def test_the_packages_missing_is_said_apart_from_the_files(installed, monkeypatch):
    monkeypatch.setattr(kk, "package_installed", lambda: False)
    p, _ = make(installed)
    assert not p.available() and "packages are missing" in p.unavailable_reason


# ------------------------------------------------------------------ synthesis
async def test_loads_on_first_use_not_before_and_speaks_int16_chunks(installed):
    p, made = make(installed)
    assert p.available() and not p.loaded and made == []
    chunks = await collect(p, "Hello there.")
    assert p.loaded and len(made) == 1 and made[0].model.endswith("kokoro-v1.0.onnx")
    pcm = b"".join(chunks)
    assert len(pcm) == 24000 * 0.5 * 2 and p.sample_rate == 24000
    assert len(chunks) == 3 and max(map(len, chunks)) == int(24000 * 0.2) * 2        # 200 ms at a time
    samples = np.frombuffer(pcm, dtype="<i2")
    assert samples.max() == int(0.25 * 32767) and samples.min() == samples.max()


async def test_a_second_sentence_does_not_load_the_model_again(installed):
    p, made = make(installed)
    await collect(p, "One.")
    await collect(p, "Two.")
    assert len(made) == 1 and [c["text"] for c in made[0].calls] == ["One.", "Two."]


async def test_a_reply_is_spoken_one_call_per_sentence_in_order_as_it_arrives(installed):
    p, made = make(installed)

    class Backend:
        samplerate = 24000

        def start(self, fill):
            pass

        def close(self):
            pass

    from connor.config import Settings
    s = Settings()
    s.tts.provider = "kokoro"
    eng = SpeechEngine({"kokoro": p}, Player(Backend), lambda: s)
    eng.start()
    r = eng.open_reply("t1")
    r.feed("Hello there. How ")
    r.feed("are you? Fine")
    for _ in range(200):
        if made and len(made[0].calls) >= 2:
            break
        await asyncio.sleep(0.01)
    assert [c["text"] for c in made[0].calls][:2] == ["Hello there.", "How are you?"]     # before the reply ended
    await r.close()
    for _ in range(200):
        if len(made[0].calls) >= 3:
            break
        await asyncio.sleep(0.01)
    assert [c["text"] for c in made[0].calls] == ["Hello there.", "How are you?", "Fine"]
    assert {c["voice"] for c in made[0].calls} == {"af_heart"}
    await eng.stop()


async def test_synthesis_runs_on_one_worker_thread_and_never_blocks_the_loop(installed):
    p, made = make(installed, delay=0.3)
    ticks = 0

    async def ticker():
        nonlocal ticks
        while True:
            await asyncio.sleep(0.01)
            ticks += 1

    t = asyncio.create_task(ticker())
    await asyncio.gather(collect(p, "One."), collect(p, "Two."))
    t.cancel()
    threads = {c["thread"] for c in made[0].calls}
    assert len(threads) == 1 and threading.get_ident() not in threads         # one thread, not the loop's
    assert ticks >= 30                       # 0.6 s of work (serialised) and the loop kept ticking through it
    await p.close()


async def test_cancelling_the_consumer_leaves_the_provider_working(installed):
    p, made = make(installed, delay=0.2)
    task = asyncio.create_task(collect(p, "A long sentence."))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(await collect(p, "Next.")) == 3                              # the next sentence still speaks
    await p.close()


# ------------------------------------------------------------------ speed and voice
def test_the_rate_slider_becomes_a_speed_within_what_the_model_takes():
    assert speed_for("+0%") == 1.0 and speed_for("+21%") == pytest.approx(1.21)
    assert speed_for("-30%") == pytest.approx(0.7)
    assert speed_for("-90%") == 0.5 and speed_for("+300%") == 2.0
    for bad in ("", "fast", "21", None, "+x%"):
        assert speed_for(bad) == 1.0


async def test_speed_voice_and_language_reach_the_model(installed):
    p, made = make(installed)
    await collect(p, "Hi.", voice="bf_emma", rate="+21%")
    await collect(p, "Hola.", voice="ef_dora")
    await collect(p, "Hi.", voice="af_bella", rate="-20%")
    got = [(c["voice"], c["lang"], round(c["speed"], 2)) for c in made[0].calls]
    assert got == [("bf_emma", "en-gb", 1.21), ("ef_dora", "es", 1.0), ("af_bella", "en-us", 0.8)]


async def test_a_voice_the_model_lacks_becomes_the_default_not_an_error(installed, caplog):
    p, made = make(installed)
    for v in ("", "nobody_here", "jf_alpha", "zf_xiaobei"):      # empty, unknown, and the two languages Connor leaves out
        await collect(p, "Hi.", voice=v)
    assert {(c["voice"], c["lang"]) for c in made[0].calls} == {("af_heart", "en-us")}
    assert p.available()


async def test_only_symbols_means_nothing_to_say_not_a_failure(installed):
    p, _ = make(installed, fail=ValueError("Nothing to synthesize, '...' produced no phonemes"))
    assert await collect(p, "...") == [] and p.available()           # no error: the voice must not flip for this


async def test_blank_text_makes_no_call(installed):
    p, made = make(installed)
    assert await collect(p, "   ") == [] and made == []


# ------------------------------------------------------------------ failures
async def test_a_model_that_will_not_load_disables_it_with_a_plain_message_until_reset(installed):
    def bad_factory(model, voices):
        raise RuntimeError("onnx says no: C:\\secret\\path\\kokoro-v1.0.onnx")
    p = KokoroTTS(models=installed, factory=bad_factory)
    with pytest.raises(TTSError) as e:
        await collect(p, "Hi.")
    assert e.value.kind == "config" and e.value.fatal
    msg = str(e.value)
    assert "install it again" in msg and "secret" not in msg and ".onnx" not in msg      # no path, no file name
    assert not p.available() and p.error == msg
    p.reset()
    assert p.available() and p.error == ""


async def test_a_failure_on_one_sentence_is_per_request_not_fatal(installed):
    p, _ = make(installed, fail=RuntimeError("session blew up"))
    with pytest.raises(TTSError) as e:
        await collect(p, "Hi.")
    assert e.value.kind == "other" and not e.value.fatal and "session" not in str(e.value)
    assert p.available()


# ------------------------------------------------------------------ memory
async def test_the_model_is_let_go_after_idle_time_and_loads_again_on_demand(installed):
    p, made = make(installed)
    p._idle_s = 0.15
    await collect(p, "Hi.")
    assert p.loaded
    await asyncio.sleep(0.5)
    assert not p.loaded                                              # about 1.3 GB back
    await collect(p, "Again.")
    assert p.loaded and len(made) == 2
    await p.close()
    assert not p.loaded


async def test_use_keeps_it_loaded(installed):
    p, made = make(installed)
    p._idle_s = 0.4
    for _ in range(4):
        await collect(p, "Hi.")
        await asyncio.sleep(0.15)
    assert p.loaded and len(made) == 1
    await p.close()


async def test_warmup_loads_only_when_installed_and_swallows_failures(installed, tmp_path_factory):
    p, made = make(installed)
    await p.warmup()
    assert p.loaded and len(made) == 1
    empty = tmp_path_factory.mktemp("none")
    q, made2 = make(empty)
    await q.warmup()
    assert made2 == []
    bad = KokoroTTS(models=installed, factory=lambda m, v: (_ for _ in ()).throw(RuntimeError("x")))
    await bad.warmup()                                               # no exception out of a warm-up
    assert not bad.available()


# ------------------------------------------------------------------ the voices file
def write_voices(models, names):
    path = kk.voices_path(models)
    with open(path, "wb") as f:
        np.savez(f, **{n: np.zeros((4, 1, 2), dtype=np.float32) for n in names})


async def test_the_voice_list_comes_from_the_voices_file(installed, monkeypatch):
    names = ["af_heart", "am_adam", "bf_emma", "bm_george", "ef_dora", "ff_siwis", "hf_alpha", "if_sara",
             "pf_dora", "jf_alpha", "zm_yunxi", "weird", "af"]
    monkeypatch.setattr(kk, "SIZES", {kk.MODEL: 8, kk.VOICES: kk.voices_path(installed).stat().st_size})
    write_voices(installed, names)
    monkeypatch.setattr(kk, "SIZES", {kk.MODEL: 8, kk.VOICES: kk.voices_path(installed).stat().st_size})
    p, made = make(installed)
    vs = await p.list_voices()
    assert made == []                                                # listing never loads the model
    ids = [v["id"] for v in vs]
    assert ids == sorted(ids) and "af_heart" in ids
    assert not {"jf_alpha", "zm_yunxi", "weird", "af"} & set(ids)    # languages Connor doesn't offer, and junk
    by = {v["id"]: v for v in vs}
    assert by["af_heart"] == {"id": "af_heart", "name": "Heart", "locale": "en-US", "language": "American English",
                              "gender": "female", "styles": [], "provider": "kokoro"}
    assert by["bm_george"]["locale"] == "en-GB" and by["bm_george"]["gender"] == "male"
    assert by["pf_dora"]["locale"] == "pt-BR"


async def test_an_unreadable_voices_file_is_a_plain_error(installed):
    p, _ = make(installed)
    with pytest.raises(TTSError, match="couldn't be read"):          # the fixture's file is 6 bytes of 'v'
        await p.list_voices()


def test_voice_info_and_pcm_helpers():
    assert voice_info("af_heart")["name"] == "Heart" and voice_info("am_michael")["gender"] == "male"
    assert voice_info("xx_odd") is None and voice_info("af_") is None and voice_info("") is None
    assert voice_info("bf_emma")["language"] == "British English"
    assert to_pcm16(np.array([0.0, 1.0, -1.0, 2.0, -2.0], dtype=np.float32)) == \
        np.array([0, 32767, -32767, 32767, -32767], dtype="<i2").tobytes()
    assert tts_kokoro.DEFAULT_VOICE == "af_heart"
