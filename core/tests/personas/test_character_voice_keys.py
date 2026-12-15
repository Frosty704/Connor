"""A Connor voice can carry a Pocket voice and a GPT-SoVITS voice (personas/store.py TTS_KEYS): saved, read back,
applied over the Voice tab's, and with GPT-SoVITS chosen the Pocket pick is the "In VR" voice that takes over."""
from __future__ import annotations

from types import SimpleNamespace as NS

from profile_helpers import core, fake_llm, isolated, svc  # noqa: F401
from connor.config import Settings
from connor.personas import effective_tts, store
from connor.voice.speech import FALLBACKS, ReplyState, SpeechEngine, SpeechItem


def settings_for(pid=None) -> Settings:
    s = Settings()
    if pid:
        s.persona.connor.profile = pid
    return s


def test_the_two_new_keys_are_voice_keys_and_start_empty():
    assert {"pocket_voice", "gptsovits_voice"} <= set(store.TTS_KEYS)
    pid = store.create("Harbor Cook", "character")["id"]
    t = store.load_meta(pid)["tts"]
    assert t["pocket_voice"] == "" and t["gptsovits_voice"] == "" and set(t) == set(store.TTS_KEYS)


def test_a_profile_saved_before_these_keys_reads_them_as_empty_and_keeps_its_own():
    pid = store.create("Old Voice", "character")["id"]
    meta = store.load_meta(pid)
    meta["tts"] = {"provider": "kokoro", "kokoro_voice": "bf_emma"}                 # what an older Connor wrote
    store.save_meta(pid, meta)
    t = store.load_meta(pid)["tts"]
    assert (t["provider"], t["kokoro_voice"], t["pocket_voice"], t["gptsovits_voice"]) == ("kokoro", "bf_emma", "", "")
    eff = effective_tts(settings_for(pid))
    assert (eff.provider, eff.pocket_voice, eff.gptsovits_voice) == ("kokoro", "", "")


async def test_saving_keeps_both_keys_and_blank_ones_mean_the_voice_tab(svc):  # noqa: F811
    pid = store.create("Harbor Cook", "character")["id"]
    await svc.save({"id": pid, "tts": {"provider": "gptsovits", "gptsovits_voice": "mira-v2", "pocket_voice": "mira-p"}})
    t = store.load_meta(pid)["tts"]
    assert (t["provider"], t["gptsovits_voice"], t["pocket_voice"]) == ("gptsovits", "mira-v2", "mira-p")
    got = svc.get(pid)
    assert got["meta"]["tts"]["gptsovits_voice"] == "mira-v2"
    await svc.save({"id": pid, "tts": {"provider": "", "gptsovits_voice": "", "pocket_voice": ""}})
    t = store.load_meta(pid)["tts"]
    assert (t["provider"], t["gptsovits_voice"], t["pocket_voice"]) == ("", "", "")
    assert effective_tts(settings_for(pid)).pocket_voice == ""


def test_a_voices_pocket_and_gptsovits_voices_are_applied_and_the_voice_tab_is_untouched():
    pid = store.create("Harbor Cook", "character")["id"]
    meta = store.load_meta(pid)
    meta["tts"].update(provider="gptsovits", gptsovits_voice="mira-v2", pocket_voice="mira-p")
    store.save_meta(pid, meta)
    s = settings_for(pid)
    t = effective_tts(s)
    assert (t.provider, t.gptsovits_voice, t.pocket_voice) == ("gptsovits", "mira-v2", "mira-p")
    assert (s.tts.provider, s.tts.gptsovits_voice, s.tts.pocket_voice) == ("azure", "", "")
    assert t.gptsovits_in_vr is True                 # the VR switch is global: a voice can't carry its own


def test_with_gptsovits_chosen_the_pocket_pick_is_what_speaks_when_gptsovits_cannot():
    pid = store.create("Harbor Cook", "character")["id"]
    meta = store.load_meta(pid)
    meta["tts"].update(provider="gptsovits", gptsovits_voice="mira-v2", pocket_voice="mira-p")
    store.save_meta(pid, meta)
    s = settings_for(pid)
    engine = SpeechEngine({}, NS(on_drain=None), settings=lambda: NS(tts=effective_tts(s)))
    assert FALLBACKS["gptsovits"][0] == "pocket"
    for prov, want in (("gptsovits", "mira-v2"), ("pocket", "mira-p")):
        got_prov, voice, _ = engine._resolve(SpeechItem("hi", ReplyState(None, 0), prov))
        assert (got_prov, voice) == (prov, want)


def test_a_voice_without_an_in_vr_pick_falls_back_to_the_voice_tabs_pocket_voice_then_the_built_in():
    pid = store.create("Harbor Cook", "character")["id"]
    meta = store.load_meta(pid)
    meta["tts"].update(provider="gptsovits", gptsovits_voice="mira-v2")
    store.save_meta(pid, meta)
    s = settings_for(pid)
    s.tts.pocket_voice = "my-default"
    engine = SpeechEngine({}, NS(on_drain=None), settings=lambda: NS(tts=effective_tts(s)))
    assert engine._resolve(SpeechItem("hi", ReplyState(None, 0), "pocket"))[1] == "my-default"
    s.tts.pocket_voice = ""
    assert engine._resolve(SpeechItem("hi", ReplyState(None, 0), "pocket"))[1] == "builtin:alba"
