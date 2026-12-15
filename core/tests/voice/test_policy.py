import asyncio

import pytest

from connor.config import Settings
from connor.voice.player import Player
from connor.voice.speech import SpeechEngine, choose_provider
from connor.voice.tts_base import TTSError, TTSProvider


def tts(**kw):
    s = Settings()
    for k, v in kw.items():
        setattr(s.tts, k, v)
    return s


# ---------------------------------------------------------------- pure policy
def test_azure_default():
    s = tts()
    assert choose_provider(s.tts, {"azure": True, "elevenlabs": True}) == ("azure", "")
    assert choose_provider(s.tts, {"azure": False, "elevenlabs": True})[0] is None


def test_elevenlabs_preferred_and_fallback():
    s = tts(provider="elevenlabs")
    assert choose_provider(s.tts, {"azure": True, "elevenlabs": True})[0] == "elevenlabs"
    assert choose_provider(s.tts, {"azure": True, "elevenlabs": False})[0] == "azure"      # always: not a setting any more
    assert choose_provider(s.tts, {"azure": False, "elevenlabs": False})[0] is None         # no Azure either: text only
    assert "fallback_to_azure" not in type(s.tts).model_fields


def test_a_reply_longer_than_the_limit_goes_to_azure():
    s = tts(provider="elevenlabs", elevenlabs_max_chars=100)
    av = {"azure": True, "elevenlabs": True}
    assert choose_provider(s.tts, av, reply_chars=80)[0] == "elevenlabs"
    assert choose_provider(s.tts, av, reply_chars=150)[0] == "azure"
    s = tts(provider="elevenlabs")                              # 0: ElevenLabs speaks every reply
    assert s.tts.elevenlabs_max_chars == 0 and choose_provider(s.tts, av, reply_chars=5000)[0] == "elevenlabs"


def test_quota_too_low():
    s = tts(provider="elevenlabs", elevenlabs_model="eleven_flash_v2_5")
    av = {"azure": True, "elevenlabs": True}
    # flash costs 0.5/char: 100 chars = 50 credits
    assert choose_provider(s.tts, av, reply_chars=100, el_remaining=60)[0] == "elevenlabs"
    assert choose_provider(s.tts, av, reply_chars=100, el_remaining=40)[0] == "azure"


# ---------------------------------------------------------------- engine with fakes
class FakeProvider(TTSProvider):
    def __init__(self, name, ok=True, fail: TTSError | None = None, delay=0.0):
        self.name, self.ok, self.fail, self.delay = name, ok, fail, delay
        self.sample_rate = 24000
        self.calls: list[str] = []

    def available(self):
        return self.ok

    @property
    def unavailable_reason(self):
        return "" if self.ok else f"{self.name} not configured"

    async def synthesize_stream(self, text, voice, opts):
        self.calls.append(text)
        if self.fail:
            if self.fail.fatal:
                self.ok = False
            raise self.fail
        for _ in range(3):
            await asyncio.sleep(self.delay)
            yield b"\x10\x00" * 240

    async def list_voices(self, refresh=False):
        return []


class FakeBackend:
    samplerate = 24000

    def start(self, fill):
        self.fill = fill

    def close(self):
        pass


async def idle(engine, timeout=2.0):
    end = asyncio.get_running_loop().time() + timeout
    while engine._busy or not engine._queue.empty():
        assert asyncio.get_running_loop().time() < end, "engine never went idle"
        await asyncio.sleep(0.005)


def make(settings, azure=None, el=None):
    notes = []
    voices = []
    az = azure or FakeProvider("azure")
    e = el or FakeProvider("elevenlabs")
    player = Player(FakeBackend)

    async def notify(t, x, lvl):
        notes.append((t, x))

    async def on_voice(p, v):
        voices.append((p, v))

    eng = SpeechEngine({"azure": az, "elevenlabs": e}, player, lambda: settings,
                       notify=notify, on_voice=on_voice)
    eng.start()
    return eng, az, e, notes, voices, player


@pytest.mark.asyncio
async def test_reply_streams_sentences_in_order():
    s = tts()
    s.tts.elevenlabs_voice_id = "v1"
    eng, az, el, notes, voices, player = make(s)
    r = eng.open_reply("t1")
    r.feed("Hello there. How ")
    r.feed("are you? Fine")
    for _ in range(100):
        if len(az.calls) >= 2:
            break
        await asyncio.sleep(0.01)
    assert az.calls[:2] == ["Hello there.", "How are you?"]   # spoken before the reply is complete
    await r.close()
    await idle(eng)
    assert az.calls == ["Hello there.", "How are you?", "Fine"]
    assert voices == [("azure", s.tts.azure_voice)]
    assert player.busy and eng.speaking
    await eng.stop()


@pytest.mark.asyncio
async def test_max_chars_buffers_then_picks_azure_for_long_reply():
    s = tts(provider="elevenlabs", elevenlabs_max_chars=30,
            elevenlabs_voice_id="v1")
    eng, az, el, *_ = make(s)
    r = eng.open_reply("t1")
    r.feed("Short one. ")
    await asyncio.sleep(0.01)
    assert az.calls == [] and el.calls == []       # still buffering
    r.feed("Now this makes it long enough. And more.")
    await r.close()
    await idle(eng)
    assert el.calls == []
    assert az.calls == ["Short one.", "Now this makes it long enough.", "And more."]
    await eng.stop()


@pytest.mark.asyncio
async def test_a_short_reply_uses_elevenlabs_under_the_limit():
    s = tts(provider="elevenlabs", elevenlabs_max_chars=300,
            elevenlabs_voice_id="v1")
    eng, az, el, *_ = make(s)
    await eng.say("Done. Timer set.")
    await idle(eng)
    assert el.calls == ["Done.", "Timer set."] and az.calls == []
    await eng.stop()


@pytest.mark.asyncio
async def test_elevenlabs_failure_falls_back_once():
    s = tts(provider="elevenlabs", elevenlabs_voice_id="v1")
    el = FakeProvider("elevenlabs", fail=TTSError("quota_exceeded", "quota"))
    eng, az, el, notes, voices, _ = make(s, el=el)
    r = eng.open_reply("t1")
    r.feed("One. Two. Three.")
    await r.close()
    await idle(eng)
    assert el.calls == ["One."]                    # disabled after the fatal error
    assert az.calls == ["One.", "Two.", "Three."]
    assert len([n for n in notes if "ElevenLabs" in n[0]]) == 1
    await eng.say("Again.")
    await idle(eng)
    assert az.calls[-1] == "Again."
    assert len([n for n in notes if "ElevenLabs" in n[0]]) == 1   # once per session
    await eng.stop()


@pytest.mark.asyncio
async def test_no_provider_is_text_only():
    s = tts()
    eng, az, el, notes, *_ = make(s, azure=FakeProvider("azure", ok=False))
    r = eng.open_reply("t1")
    r.feed("Nobody can hear this.")
    await r.close()
    await idle(eng)
    assert az.calls == [] and not eng.speaking
    await eng.stop()


@pytest.mark.asyncio
async def test_azure_auth_failure_is_text_only_with_notice():
    s = tts()
    az = FakeProvider("azure", fail=TTSError("401", "auth"))
    eng, az, el, notes, *_ = make(s, azure=az)
    await eng.say("Hello. World.")
    await idle(eng)
    assert az.calls == ["Hello."]
    assert len(notes) == 1 and "unavailable" in notes[0][0]
    await eng.stop()


@pytest.mark.asyncio
async def test_stop_now_cancels_reply_and_queue():
    s = tts()
    az = FakeProvider("azure", delay=0.05)
    eng, az, el, notes, voices, player = make(s, azure=az)
    r = eng.open_reply("t1")
    r.feed("One. Two. Three. Four. ")
    await asyncio.sleep(0.02)
    assert eng.stop_now() is True
    assert not player.busy
    r.feed("Five. ")                                # ignored after barge-in
    await r.close()
    await idle(eng)
    assert az.calls == ["One."]
    assert not eng.speaking
    await eng.stop()


@pytest.mark.asyncio
async def test_tts_disabled():
    s = tts(enabled=False)
    eng, az, *_ = make(s)
    await eng.say("Hi.")
    await idle(eng)
    assert az.calls == []
    await eng.stop()
