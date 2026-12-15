"""The Windows voices provider: against a stand-in for comtypes (what is called, and on which thread), and once
against the real SAPI, silently into memory (no audio output)."""
import asyncio
import sys
import threading
import types

import pytest

from connor.voice import tts_sapi
from connor.voice.tts_base import TTSError, TTSOptions
from connor.voice.tts_sapi import SapiTTS, sapi_rate

AUDIO = b"\x01\x00" * 30000                               # 60000 bytes = 1.36 s at 22.05 kHz


class FakeToken:
    def __init__(self, id_, desc, lang="409", gender="Female"):
        self.Id, self._d, self._a = id_, desc, {"Language": lang, "Gender": gender}

    def GetDescription(self):
        return self._d

    def GetAttribute(self, name):
        return self._a[name]


class FakeVoices:
    def __init__(self, toks):
        self.toks, self.Count = toks, len(toks)

    def Item(self, i):
        return self.toks[i]


class Com:
    """A fake `comtypes` and `comtypes.client`, recording what the provider does and on which thread."""

    def __init__(self, fail_create=False):
        self.log: list[tuple] = []
        self.threads: set[int] = set()
        self.fail_create = fail_create
        self.toks = [FakeToken("tok-david", "Microsoft David Desktop - English (United States)", "409", "Male"),
                     FakeToken("tok-zira", "Microsoft Zira Desktop - English (United States)", "409", "Female")]
        com = self

        class SpVoice:
            def __init__(self):
                self.Rate, self.Voice, self.AudioOutputStream = 0, com.toks[0], None

            def GetVoices(self):
                return FakeVoices(com.toks)

            def Speak(self, text, flags):
                com.threads.add(threading.get_ident())
                com.log.append(("speak", text, flags, self.Rate, self.Voice.Id))
                self.AudioOutputStream.data = AUDIO
                return 1

        class Stream:
            Format = None

            def GetData(self):
                return tuple(self.data)

        def create(prog_id):
            com.threads.add(threading.get_ident())
            if com.fail_create:
                raise OSError("class not registered")
            com.log.append(("create", prog_id))
            return {"SAPI.SpVoice": SpVoice, "SAPI.SpMemoryStream": Stream,
                    "SAPI.SpAudioFormat": lambda: types.SimpleNamespace(Type=None)}[prog_id]()

        self.mod = types.ModuleType("comtypes")
        self.mod.COINIT_APARTMENTTHREADED = 2
        self.mod.CoInitializeEx = lambda flags: (com.threads.add(threading.get_ident()), com.log.append(("coinit",)))
        self.mod.CoUninitialize = lambda: com.log.append(("couninit",))
        self.client = types.ModuleType("comtypes.client")
        self.client.CreateObject = create
        self.mod.client = self.client

    def install(self, monkeypatch):
        monkeypatch.setitem(sys.modules, "comtypes", self.mod)
        monkeypatch.setitem(sys.modules, "comtypes.client", self.client)


@pytest.fixture
def com(monkeypatch):
    c = Com()
    c.install(monkeypatch)
    monkeypatch.setattr(SapiTTS, "available", lambda self: not self._disabled)      # no real find_spec here
    return c


async def collect(p, text="Hello there.", voice="", rate="+0%"):
    return [c async for c in p.synthesize_stream(text, voice, TTSOptions(rate=rate))]


# ------------------------------------------------------------------ the rate curve
def test_the_rate_slider_maps_onto_saps_curve():
    assert sapi_rate("+0%") == 0
    assert sapi_rate("+21%") == 2                       # 1.21x: SAPI +2 is about 1.24x (each +10 triples the speed)
    assert sapi_rate("+100%") == 6 and sapi_rate("+500%") == 10
    assert sapi_rate("-50%") == -6 and sapi_rate("-99%") == -10
    for bad in ("", None, "fast", "+x%"):
        assert sapi_rate(bad) == 0


# ------------------------------------------------------------------ against a fake comtypes
async def test_speaks_into_memory_as_plain_text_on_its_own_com_thread(com):
    p = SapiTTS()
    chunks = await collect(p, "Hello <b>there</b>.", rate="+21%")
    assert b"".join(chunks) == AUDIO and p.sample_rate == 22050
    assert max(map(len, chunks)) == int(22050 * 0.2) * 2 and len(chunks) == 7          # 200 ms at a time
    speaks = [e for e in com.log if e[0] == "speak"]
    assert speaks == [("speak", "Hello <b>there</b>.", 16, 2, "tok-david")]            # 16 is SAPI's SVSFIsNotXML: not read as markup
    assert com.log[0] == ("coinit",)                                       # COM was started before anything was made
    assert threading.get_ident() not in com.threads and len(com.threads) == 1   # one thread, not the event loop's
    await p.close()
    assert com.log[-1] == ("couninit",)


async def test_the_voice_is_chosen_by_id_and_unknown_ones_use_the_default(com, caplog):
    p = SapiTTS()
    await collect(p, "One.", voice="tok-zira")
    await collect(p, "Two.", voice="tok-zira")
    await collect(p, "Three.", voice="not-installed")
    await collect(p, "Four.", voice="")
    voices = [e[4] for e in com.log if e[0] == "speak"]
    assert voices == ["tok-zira", "tok-zira", "tok-zira", "tok-zira"]      # stays on the last good one: no flip-flop
    await p.close()


async def test_blank_text_is_not_spoken(com):
    p = SapiTTS()
    assert await collect(p, "  ") == [] and not [e for e in com.log if e[0] == "speak"]
    await p.close()


async def test_list_voices_names_them_without_ids_in_the_name(com):
    p = SapiTTS()
    vs = await p.list_voices()
    assert vs == [
        {"id": "tok-david", "name": "Microsoft David Desktop - English (United States)", "locale": "en-US",
         "gender": "male", "styles": [], "provider": "sapi"},
        {"id": "tok-zira", "name": "Microsoft Zira Desktop - English (United States)", "locale": "en-US",
         "gender": "female", "styles": [], "provider": "sapi"}]
    await p.close()


def test_a_language_id_becomes_a_locale():
    assert tts_sapi._locale("409") == "en-US" and tts_sapi._locale("809;9") == "en-GB"
    assert tts_sapi._locale("zzz") == "" and tts_sapi._locale("") == ""


async def test_sapi_that_cannot_start_disables_itself_with_a_plain_message(monkeypatch):
    c = Com(fail_create=True)
    c.install(monkeypatch)
    monkeypatch.setattr(SapiTTS, "available", lambda self: not self._disabled)
    p = SapiTTS()
    with pytest.raises(TTSError) as e:
        await collect(p)
    assert e.value.kind == "config" and "couldn't start" in str(e.value) and "registered" not in str(e.value)
    assert not p.available() and p.unavailable_reason == str(e.value)
    p.reset()
    assert p.available()
    await p.close()


async def test_a_failure_while_speaking_is_per_sentence(com):
    p = SapiTTS()
    await collect(p, "fine")
    p._voice.Speak = lambda text, flags: (_ for _ in ()).throw(OSError("device lost"))
    with pytest.raises(TTSError) as e:
        await asyncio.wait_for(collect(p, "oops"), 5)
    assert e.value.kind == "other" and "device lost" not in str(e.value)
    await p.close()


async def test_unavailable_off_windows(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    p = SapiTTS()
    assert "need Windows" in p.unavailable_reason
    with pytest.raises(TTSError):
        await collect(p)


# ------------------------------------------------------------------ the real thing, silently
@pytest.mark.real_sapi
@pytest.mark.skipif(sys.platform != "win32", reason="Windows voices")
async def test_real_sapi_speaks_into_memory_and_lists_its_voices():
    p = SapiTTS()
    try:
        if not p.available():
            pytest.skip("comtypes isn't installed")
        try:
            voices = await p.list_voices()
        except TTSError as e:
            pytest.skip(f"no Windows voice on this PC: {e}")
        assert voices and all(v["id"] and v["name"] and v["provider"] == "sapi" for v in voices)
        pcm = b"".join(await collect(p, "Hello there. This is a test."))
        assert len(pcm) > 22050 * 2 * 0.5                               # more than half a second of audio
        assert any(pcm[i] or pcm[i + 1] for i in range(0, len(pcm), 2))   # not silence
        fast = b"".join(await collect(p, "Hello there. This is a test.", rate="+100%"))
        assert len(fast) < len(pcm)                                     # the rate does something
        other = b"".join(await collect(p, "Hello there.", voice=voices[-1]["id"]))
        assert other
    finally:
        await p.close()
