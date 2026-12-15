"""Who speaks: the chosen voice, then Kokoro if it is installed, then the Windows voices, so there is always one.
A free choice never falls back to a paid one. Fresh installs and the owner's saved settings."""
import asyncio
import json

from connor.config import Settings, SettingsStore
from connor.voice.player import Player
from connor.voice.speech import FALLBACKS, SpeechEngine, choose_provider, first_available
from connor.voice.tts_base import TTSError, TTSProvider

ALL = ("azure", "elevenlabs", "kokoro", "sapi")


def av(**kw):
    return {n: kw.get(n, False) for n in ALL}


def tts(**kw):
    s = Settings()
    for k, v in kw.items():
        setattr(s.tts, k, v)
    return s


# ------------------------------------------------------------------ the pure policy
def test_a_fresh_install_with_no_key_speaks_with_kokoro_when_installed_else_windows_else_text():
    s = tts()
    assert s.tts.provider == "azure" and s.tts.kokoro_voice == "af_heart" and s.tts.sapi_voice == ""
    assert choose_provider(s.tts, av(kokoro=True, sapi=True))[0] == "kokoro"
    assert choose_provider(s.tts, av(sapi=True)) == ("sapi", "azure unavailable")
    assert choose_provider(s.tts, av()) == (None, "azure unavailable")            # not Windows, nothing installed


def test_a_working_azure_is_unchanged_whatever_else_is_installed():
    s = tts()
    assert choose_provider(s.tts, av(azure=True, kokoro=True, sapi=True)) == ("azure", "")
    s = tts(provider="elevenlabs", elevenlabs_voice_id="v")
    assert choose_provider(s.tts, av(azure=True, elevenlabs=True, kokoro=True, sapi=True)) == ("elevenlabs", "")


def test_the_order_when_the_chosen_cannot_speak():
    s = tts(provider="elevenlabs")
    assert choose_provider(s.tts, av(azure=True, kokoro=True, sapi=True))[0] == "azure"       # as it always was
    assert choose_provider(s.tts, av(kokoro=True, sapi=True))[0] == "kokoro"
    assert choose_provider(s.tts, av(sapi=True))[0] == "sapi"
    assert choose_provider(s.tts, av())[0] is None
    s = tts(provider="kokoro")
    assert choose_provider(s.tts, av(kokoro=True, azure=True, sapi=True)) == ("kokoro", "")
    assert choose_provider(s.tts, av(azure=True, sapi=True))[0] == "sapi"                       # never a paid one
    assert choose_provider(s.tts, av(azure=True, elevenlabs=True))[0] is None
    s = tts(provider="sapi")
    assert choose_provider(s.tts, av(sapi=True, kokoro=True))[0] == "sapi"
    assert choose_provider(s.tts, av(kokoro=True, azure=True))[0] == "kokoro"


def test_elevenlabs_keeps_its_quota_rules_and_now_hands_over_to_local_voices_too():
    s = tts(provider="elevenlabs", elevenlabs_max_chars=100)
    a = av(azure=True, elevenlabs=True, kokoro=True)
    assert choose_provider(s.tts, a, reply_chars=150)[0] == "azure"
    assert choose_provider(s.tts, av(elevenlabs=True, kokoro=True), reply_chars=150)[0] == "elevenlabs"
    s = tts(provider="elevenlabs")
    assert choose_provider(s.tts, av(elevenlabs=True, kokoro=True), reply_chars=100, el_remaining=40)[0] == "kokoro"
    assert choose_provider(s.tts, av(elevenlabs=True), reply_chars=100, el_remaining=40)[0] == "elevenlabs"


def test_the_fallback_table_has_no_loops_and_no_paid_voice_after_a_free_one():
    for chosen, later in FALLBACKS.items():
        assert chosen not in later and len(set(later)) == len(later)
    assert "azure" not in FALLBACKS["kokoro"] + FALLBACKS["sapi"]
    assert "elevenlabs" not in sum(FALLBACKS.values(), ())
    assert first_available("azure", av(kokoro=True, sapi=True), skip={"kokoro"}) == "sapi"
    assert first_available("nonsense", av(sapi=True)) == "sapi"


# ------------------------------------------------------------------ the engine, with fakes
class Fake(TTSProvider):
    def __init__(self, name, ok=True, fail=None, fail_after_audio=False):
        self.name, self.ok, self.fail, self.mid = name, ok, fail, fail_after_audio
        self.sample_rate = 24000
        self.calls: list[tuple[str, str, str]] = []

    def available(self):
        return self.ok

    @property
    def unavailable_reason(self):
        return "" if self.ok else f"{self.name} not configured"

    async def synthesize_stream(self, text, voice, opts):
        self.calls.append((text, voice, opts.rate))
        if self.fail and not self.mid:
            if self.fail.fatal:
                self.ok = False
            raise self.fail
        yield b"\x10\x00" * 240
        if self.fail and self.mid:
            raise self.fail

    async def list_voices(self, refresh=False):
        return []


class Backend:
    samplerate = 24000

    def start(self, fill):
        pass

    def close(self):
        pass


def build(settings, **fakes):
    notes, voices = [], []
    provs = {n: fakes.get(n) or Fake(n, ok=False) for n in ALL}

    async def notify(t, x, lvl):
        notes.append((t, x, lvl))

    async def on_voice(p, v):
        voices.append((p, v))

    eng = SpeechEngine(provs, Player(Backend), lambda: settings, notify=notify, on_voice=on_voice)
    eng.start()
    return eng, provs, notes, voices


async def idle(eng):
    end = asyncio.get_running_loop().time() + 3
    while eng._busy or not eng._queue.empty():
        assert asyncio.get_running_loop().time() < end, "never idle"
        await asyncio.sleep(0.005)


async def speak(eng, *sentences):
    r = eng.open_reply("t")
    for s in sentences:
        r.feed(s + " ")
    await r.close()
    await idle(eng)


async def test_no_key_and_kokoro_installed_it_speaks_with_kokoro_and_says_which():
    s = tts(kokoro_voice="bf_emma", rate="+10%")
    eng, p, notes, voices = build(s, kokoro=Fake("kokoro"), sapi=Fake("sapi"))
    await speak(eng, "Hello there.")
    assert p["kokoro"].calls == [("Hello there.", "bf_emma", "+10%")] and p["sapi"].calls == [] and notes == []
    assert voices == [("kokoro", "bf_emma")]
    await eng.stop()


async def test_no_key_nothing_installed_it_speaks_with_the_windows_voice():
    s = tts(sapi_voice="tok-zira")
    eng, p, notes, voices = build(s, sapi=Fake("sapi"))
    await speak(eng, "Hello there.")
    assert p["sapi"].calls == [("Hello there.", "tok-zira", "+0%")] and voices == [("sapi", "tok-zira")]
    assert eng.any_available
    await eng.stop()


async def test_azure_failing_goes_to_kokoro_then_the_windows_voice_and_the_reply_stays_there():
    net = TTSError("network down", "network")
    eng, p, notes, voices = build(tts(), azure=Fake("azure", fail=net),
                                  kokoro=Fake("kokoro", fail=TTSError("model stalled", "other")), sapi=Fake("sapi"))
    await speak(eng, "One.", "Two.", "Three.")
    assert [c[0] for c in p["azure"].calls] == ["One."]               # asked once
    assert [c[0] for c in p["kokoro"].calls] == ["One."]              # then once
    assert [c[0] for c in p["sapi"].calls] == ["One.", "Two.", "Three."]   # the rest of the reply isn't retried
    assert [t for t, _, _ in notes] == ["Azure unavailable - using Kokoro voice",
                                        "Kokoro unavailable - using Windows voice"]
    assert voices == [("sapi", "")]
    await eng.stop()


async def test_a_free_choice_never_falls_back_to_a_paid_voice():
    eng, p, notes, _ = build(tts(provider="kokoro"), azure=Fake("azure"), elevenlabs=Fake("elevenlabs"),
                             kokoro=Fake("kokoro", fail=TTSError("stalled", "other")), sapi=Fake("sapi"))
    await speak(eng, "Hi.")
    assert p["azure"].calls == [] and p["elevenlabs"].calls == []
    assert [c[0] for c in p["kokoro"].calls] == ["Hi."] and [c[0] for c in p["sapi"].calls] == ["Hi."]
    await eng.stop()


async def test_elevenlabs_failing_goes_to_azure_first_then_the_local_voices():
    s = tts(provider="elevenlabs", elevenlabs_voice_id="v1")
    boom = TTSError("quota", "quota")
    eng, p, notes, _ = build(s, elevenlabs=Fake("elevenlabs", fail=boom), azure=Fake("azure", fail=boom),
                             kokoro=Fake("kokoro"))
    await speak(eng, "Hi.")
    assert [c[0] for c in p["elevenlabs"].calls] == ["Hi."] and [c[0] for c in p["azure"].calls] == ["Hi."]
    assert [c[0] for c in p["kokoro"].calls] == ["Hi."] and p["sapi"].calls == []
    assert [t for t, _, _ in notes] == ["ElevenLabs unavailable - using Azure voice",
                                        "Azure unavailable - using Kokoro voice"]
    await eng.stop()


async def test_each_voice_gets_its_own_voice_setting_when_it_takes_over():
    s = tts(azure_voice="az-voice", kokoro_voice="am_adam", sapi_voice="tok-david", rate="+30%")
    eng, p, _, _ = build(s, azure=Fake("azure", fail=TTSError("x", "network")),
                         kokoro=Fake("kokoro", fail=TTSError("x", "other")), sapi=Fake("sapi"))
    await speak(eng, "Hi.")
    assert p["azure"].calls == [("Hi.", "az-voice", "+30%")]
    assert p["kokoro"].calls == [("Hi.", "am_adam", "+30%")]
    assert p["sapi"].calls == [("Hi.", "tok-david", "+30%")]
    await eng.stop()


async def test_a_sentence_already_half_spoken_is_not_spoken_again_by_another_voice():
    eng, p, notes, _ = build(tts(), azure=Fake("azure", fail=TTSError("cut", "network"), fail_after_audio=True),
                             kokoro=Fake("kokoro"))
    await speak(eng, "Hi.")
    assert p["kokoro"].calls == [] and notes == []
    await eng.stop()


async def test_when_nobody_can_speak_the_error_is_a_notice_with_the_error_level_and_no_crash():
    dead = TTSError("no key", "config")
    eng, p, notes, _ = build(tts(), azure=Fake("azure", fail=dead))
    await speak(eng, "Hi.")
    assert notes == [("Speech output unavailable", "no key - replies will be text-only.", "error")]    # error earcon
    await eng.stop()


async def test_a_preview_speaks_the_voice_asked_for_and_never_another():
    eng, p, notes, _ = build(tts(), azure=Fake("azure", fail=TTSError("bad", "network")), kokoro=Fake("kokoro"))
    await eng.preview("azure", "some-voice", "Hello there.")
    await idle(eng)
    assert p["kokoro"].calls == [] and [t for t, _, _ in notes] == ["Voice preview failed"]
    await eng.stop()


# ------------------------------------------------------------------ the owner's copy
OWNER_LIKE = {"tts": {"enabled": True, "provider": "azure", "azure_voice": "en-US-SomeNeural", "azure_style": "",
                      "rate": "+21%", "pitch": "+0%", "elevenlabs_voice_id": "abc", "elevenlabs_model": "eleven_flash_v2_5",
                      "elevenlabs_short_only": True, "elevenlabs_short_max_chars": 200, "fallback_to_azure": True,
                      "output_device": "Some Mixer Input", "volume": 0.3, "thinking_sound": True,
                      "thinking_sound_delay_ms": 200}}


def test_saved_settings_keep_the_choice_and_gain_only_the_new_defaults(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps(OWNER_LIKE), encoding="utf-8")
    t = SettingsStore(path).s.tts
    assert (t.provider, t.azure_voice, t.rate, t.volume, t.output_device) == \
        ("azure", "en-US-SomeNeural", "+21%", 0.3, "Some Mixer Input")
    assert (t.kokoro_voice, t.sapi_voice) == ("af_heart", "")
    assert choose_provider(t, av(azure=True, kokoro=True, sapi=True)) == ("azure", "")     # still Azure
    assert choose_provider(t, av(sapi=True))[0] == "sapi"                                   # and a voice if Azure drops


def test_the_new_choices_save_and_load_and_the_old_ones_still_do(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"tts": {"provider": "elevenlabs"}}), encoding="utf-8")
    assert SettingsStore(path).s.tts.provider == "elevenlabs"
    path.write_text(json.dumps({"tts": {"provider": "kokoro", "kokoro_voice": "bf_emma", "sapi_voice": "x"}}),
                    encoding="utf-8")
    t = SettingsStore(path).s.tts
    assert (t.provider, t.kokoro_voice, t.sapi_voice) == ("kokoro", "bf_emma", "x")
