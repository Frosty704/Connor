"""UX chunk 3c: settings nobody changed became fixed values, and pairs that said one thing became one control.
Each saved choice moves once (connor/modules/migrate.py, the ux3c_* steps): a merged control takes the saved choice,
a fixed one drops the old key and says in the log when the value differed. Files with the removed keys load."""
from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from connor.config import LLM, STT, TTS, VR, Overlay, SettingsStore
from connor.modules import migrate
from connor.voice import tuning

UX3C = [s for s in migrate.ALL_STEPS if s.startswith("ux3c_")]
RENDERER = Path(__file__).resolve().parents[3] / "app" / "renderer"


def load(tmp_path, raw: dict, steps=None) -> tuple[SettingsStore, dict]:
    """A file from before: every other step done, the ux3c ones still to run (or the named ones)."""
    pending = steps or UX3C
    raw = {**raw, "modules": {**raw.get("modules", {}), "migrated": [s for s in migrate.ALL_STEPS if s not in pending]}}
    p = tmp_path / "settings.json"
    p.write_text(json.dumps(raw), encoding="utf-8")
    st = SettingsStore(p)
    assert not p.with_suffix(".bad.json").exists()
    return st, json.loads(p.read_text(encoding="utf-8"))


# ---------------------------------------------------------------- the steps exist, in order, and are recorded
def test_the_steps_are_registered_and_recorded(tmp_path):
    assert UX3C == ["ux3c_llm_general", "ux3c_speech", "ux3c_vr_overlay", "ux3c_vrchat", "ux3c_agents"]
    st, saved = load(tmp_path, {})
    assert set(UX3C) <= set(saved["modules"]["migrated"])
    assert len(list(tmp_path.glob("settings.backup-*.json"))) == 1                # the untouched file first


def test_a_fresh_install_skips_them_and_has_the_new_shape(tmp_path):
    st = SettingsStore(tmp_path / "settings.json")
    assert set(UX3C) <= set(st.s.modules.migrated) and not list(tmp_path.glob("settings.backup-*.json"))
    assert (st.s.llm.route_to_smart, st.s.llm.web, st.s.overlay.caption, st.s.tts.elevenlabs_max_chars) == ("captures", True, "said_reply", 0)


# ---------------------------------------------------------------- language model
@pytest.mark.parametrize("vision,pc,want", [(True, False, "captures"), (False, False, "never"), (True, True, "captures_and_pc"),
                                            (False, True, "captures_and_pc")])
def test_routing_checkboxes_become_one_choice(tmp_path, vision, pc, want):
    st, saved = load(tmp_path, {"llm": {"route_vision_to_smart": vision, "route_pc_tasks_to_smart": pc}})
    assert st.s.llm.route_to_smart == want == saved["llm"]["route_to_smart"]
    assert not {"route_vision_to_smart", "route_pc_tasks_to_smart"} & set(saved["llm"])
    assert (st.s.llm.route_vision_to_smart, st.s.llm.route_pc_tasks_to_smart) == (want != "never", want == "captures_and_pc")


@pytest.mark.parametrize("search,fetch,want", [(True, True, True), (False, True, False), (True, False, False), (False, False, False)])
def test_web_switches_become_one_and_a_switch_that_was_off_stays_off(tmp_path, search, fetch, want):
    st, saved = load(tmp_path, {"llm": {"web_search": search, "web_fetch": fetch}})
    assert st.s.llm.web is want and saved["llm"]["web"] is want
    assert not {"web_search", "web_fetch"} & set(saved["llm"])
    assert (st.s.llm.web_search, st.s.llm.web_fetch) == (want, want)             # what the agent reads
    raw = {"llm": {"web_search": search, "web_fetch": fetch}}                    # the step itself, before the model re-saves the file
    migrate.STEPS["ux3c_llm_general"](raw)
    assert raw["llm"]["web"] is want and not {"web_search", "web_fetch"} & set(raw["llm"])


def test_fixed_llm_general_and_pc_values_are_dropped_and_reported(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="connor.modules.migrate")
    st, saved = load(tmp_path, {"llm": {"max_tokens": 2000, "tool_search": False, "fast_effort": "low"},
                                "general": {"timezone": "Europe/Paris", "user_name": "Sam"},
                                "pc": {"steam_library_scan": False, "allow_shell": True}})
    assert "max_tokens" not in saved["llm"] and "tool_search" not in saved["llm"] and saved["llm"]["fast_effort"] == "low"
    assert "timezone" not in saved["general"] and saved["general"]["user_name"] == "Sam"
    assert saved["pc"] == {"allow_shell": True}
    assert (st.s.llm.max_tokens, st.s.llm.tool_search, st.s.general.timezone) == (8192, True, "")
    for what in ("llm.max_tokens was 2000", "llm.tool_search was False", "general.timezone was 'Europe/Paris'",
                 "pc.steam_library_scan was False"):
        assert what in caplog.text, what                                         # the install whose behaviour changes is told


@pytest.mark.parametrize("old,told", [("int8", False), ("int8_float16", False), ("float32", True)])
def test_the_compute_type_is_chosen_by_device_and_never_said_to_be_fixed(tmp_path, caplog, old, told):
    caplog.set_level(logging.INFO, logger="connor.modules.migrate")
    st, saved = load(tmp_path, {"stt": {"whisper_compute_type": old}})
    assert "whisper_compute_type" not in saved["stt"]
    assert ("stt.whisper_compute_type was 'float32'; it is chosen by device now" in caplog.text) is told
    assert "fixed at 'int8_float16'" not in caplog.text


def test_a_value_equal_to_the_fixed_one_is_dropped_without_a_word(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="connor.modules.migrate")
    load(tmp_path, {"llm": {"max_tokens": 8192}, "general": {"timezone": ""}, "pc": {"steam_library_scan": True}})
    assert "is fixed at" not in caplog.text


# ---------------------------------------------------------------- speech
@pytest.mark.parametrize("web,azure,engine,want", [
    ("", "en-US", "whisper", "en-US"),                 # nothing set
    ("fr-FR", "en-US", "webspeech", "fr-FR"),          # the browser's, the one that is not the default
    ("fr-FR", "en-US", "azure", "fr-FR"),              # Azure's is the default, so the browser's wins whatever the engine
    ("", "de-DE", "webspeech", "de-DE"),
    ("fr-FR", "de-DE", "webspeech", "fr-FR"),          # both set: the saved engine's
    ("fr-FR", "de-DE", "azure", "de-DE"),
    ("fr-FR", "fr-FR", "whisper", "fr-FR"),
])
def test_one_locale_for_both_cloud_engines(tmp_path, caplog, web, azure, engine, want):
    caplog.set_level(logging.INFO, logger="connor.modules.migrate")
    st, saved = load(tmp_path, {"stt": {"webspeech_lang": web, "azure_language": azure, "engine": engine}})
    assert st.s.stt.azure_language == want and "webspeech_lang" not in saved["stt"]
    changed = want != azure and web != ""                                         # the merge moved the Azure locale: say so, once
    assert caplog.text.count(f"the Azure language (stt.azure_language) was {azure!r} and is {want!r} now") == (1 if changed else 0)


@pytest.mark.parametrize("short_only,chars,want", [(True, 200, 200), (False, 200, 0), (True, 300, 300), (False, 300, 0)])
def test_the_quota_saver_is_one_number(tmp_path, short_only, chars, want):
    st, saved = load(tmp_path, {"tts": {"elevenlabs_short_only": short_only, "elevenlabs_short_max_chars": chars}})
    assert st.s.tts.elevenlabs_max_chars == want == saved["tts"]["elevenlabs_max_chars"]
    assert not {"elevenlabs_short_only", "elevenlabs_short_max_chars"} & set(saved["tts"])


def test_a_bad_quota_number_never_fails_the_file():
    assert [TTS(elevenlabs_max_chars=v).elevenlabs_max_chars for v in (-5, "x", None, 12.7, float("inf"), 10**9)] == [0, 0, 0, 12, 0, 100000]


def test_fixed_speech_values_are_dropped_and_reported(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="connor.modules.migrate")
    old = {"whisper_compute_type": "float32", "parakeet_threads": 8, "parakeet_gpu_preview_ms": 2500, "max_utterance_s": 30,
           "min_speech_ms": 100, "continuous_idle_off_s": 20, "wake_follow_s": 10, "whisper_model": "small"}
    st, saved = load(tmp_path, {"stt": old, "tts": {"fallback_to_azure": False}})
    assert not (set(old) - {"whisper_model"}) & set(saved["stt"]) and "fallback_to_azure" not in saved["tts"]
    assert st.s.stt.whisper_model == "small"
    for what in ("stt.whisper_compute_type was 'float32'", "stt.parakeet_threads was 8", "stt.max_utterance_s was 30",
                 "stt.continuous_idle_off_s was 20", "tts.fallback_to_azure was False"):
        assert what in caplog.text, what


def test_the_fixed_voice_values_are_what_the_settings_defaulted_to():
    assert (tuning.MIN_SPEECH_MS, tuning.MAX_UTTERANCE_S, tuning.IDLE_OFF_S, tuning.WAKE_FOLLOW_S, tuning.PARAKEET_THREADS,
            tuning.PREVIEW_INTERVAL_MS) == (250.0, 60.0, 8.0, 6.0, 4, 1000.0)
    assert (tuning.whisper_compute_type("cuda"), tuning.whisper_compute_type("cpu")) == ("int8_float16", "int8")
    removed = {"whisper_compute_type", "parakeet_threads", "parakeet_gpu_preview_ms", "max_utterance_s", "min_speech_ms",
               "continuous_idle_off_s", "wake_follow_s", "webspeech_lang"}
    assert not removed & set(STT.model_fields) and not {"fallback_to_azure", "elevenlabs_short_only"} & set(TTS.model_fields)


def test_the_listener_uses_the_fixed_values_whatever_a_stt_object_says():
    import types
    from connor.voice.continuous import ContinuousListener
    liar = types.SimpleNamespace(barge_in=False, barge_in_sensitivity=0.5, endpoint_silence_ms=700,
                                 min_speech_ms=1, max_utterance_s=1, continuous_idle_off_s=99)
    lst = ContinuousListener(liar, ListenerCallbacksStub(), vad_factory=lambda: None)
    assert (lst.min_speech_ms, lst.seg.cfg.max_utterance_s, lst.idle_off_s) == (250.0, 60.0, 0.0)


def ListenerCallbacksStub():
    from connor.voice.continuous import ListenerCallbacks
    return ListenerCallbacks()


# ---------------------------------------------------------------- VR and overlay
@pytest.mark.parametrize("vr_s,ov_s,want", [
    (6.0, 8.0, 6.0),        # the owner's shape: the headset's is the one that changed
    (8.0, 12.0, 12.0),      # only the overlay's changed
    (6.0, 12.0, 6.0),       # both changed and differ: the headset's
    (8.0, 8.0, 8.0), (None, None, 8.0), (None, 20.0, 20.0)])
def test_one_card_time(tmp_path, vr_s, ov_s, want):
    raw = {"vr": {} if vr_s is None else {"popup_seconds": vr_s}, "overlay": {} if ov_s is None else {"seconds": ov_s}}
    st, saved = load(tmp_path, raw)
    assert st.s.vr.popup_seconds == want and "seconds" not in saved["overlay"]


@pytest.mark.parametrize("keys,want", [
    ({}, "said_reply"),
    ({"transcription": True, "transcription_vr": True, "reply": True, "reply_vr": True}, "said_reply"),
    ({"transcription": False, "transcription_vr": False}, "off"),
    ({"transcription": False, "transcription_vr": False, "reply": True, "reply_vr": True}, "off"),     # no reply-only value
    ({"reply": False, "reply_vr": False}, "said"),
    ({"reply": False}, "said"),                                                                          # a place that lost its reply
    ({"reply_vr": False}, "said"),
    ({"transcription": False}, "said_reply"),                                                            # still on in the headset
    ({"transcription": False, "reply_vr": False}, "said"),
])
def test_the_four_caption_checkboxes_become_one_choice(tmp_path, keys, want):
    st, saved = load(tmp_path, {"overlay": dict(keys)})
    assert st.s.overlay.caption == want
    assert not {"transcription", "transcription_vr", "reply", "reply_vr"} & set(saved["overlay"])


def test_fixed_vr_values_are_dropped_and_the_wrist_offsets_stay(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="connor.modules.migrate")
    wrist = {"wrist_pitch_deg": -57.3, "wrist_yaw_deg": 113.7, "wrist_roll_deg": -127.3, "wrist_x_cm": 6.2, "wrist_y_cm": -1.2,
             "wrist_z_cm": 11.9}
    st, saved = load(tmp_path, {"vr": {"capture_pending_s": 30, "frame_aspect": "square", **wrist},
                                "overlay": {"desktop_when_headset_off": False}})
    assert {k: saved["vr"][k] for k in wrist} == wrist and "capture_pending_s" not in saved["vr"] and "frame_aspect" not in saved["vr"]
    assert "desktop_when_headset_off" not in saved["overlay"]
    for what in ("vr.capture_pending_s was 30", "vr.frame_aspect was 'square'", "overlay.desktop_when_headset_off was False"):
        assert what in caplog.text, what


def test_the_wrist_reset_button_writes_the_starting_position():
    """vr.js holds the six numbers: they have to be the ones the VR code starts from."""
    from connor.vr.mathutil import WRIST_DEFAULT
    js = (RENDERER / "tabs" / "vr.js").read_text(encoding="utf-8")
    line = next(l for l in js.splitlines() if l.strip().startswith("const WRIST_DEFAULT"))
    import re
    found = {k: float(v) for k, v in re.findall(r"(wrist_\w+): (-?[\d.]+)", line)}
    assert found == WRIST_DEFAULT
    assert {k: getattr(VR(), k) for k in WRIST_DEFAULT} == WRIST_DEFAULT          # and the model's defaults


# ---------------------------------------------------------------- VRChat
@pytest.mark.parametrize("pause,mine,want", [(700, 700, 700), (400, 700, 400), (700, 500, 500), (400, 500, 500), (400, None, 400),
                                             (None, 500, 500)])
def test_one_silence_to_end(tmp_path, pause, mine, want):
    raw = {"modules": {"vrchat": {} if pause is None else {"speech_pause_ms": pause}}, "stt": {} if mine is None else {"endpoint_silence_ms": mine}}
    st, saved = load(tmp_path, raw)
    assert st.s.stt.endpoint_silence_ms == want and "speech_pause_ms" not in saved["modules"]["vrchat"]


@pytest.mark.parametrize("chat,main", [(True, True), (False, True), (True, False), (False, False)])
def test_the_chatbox_sounds_follow_the_sounds_switch_which_is_left_alone(tmp_path, caplog, chat, main):
    """A muted chatbox cue must not silence Connor's own listening, done, error and thinking sounds."""
    caplog.set_level(logging.INFO, logger="connor.modules.migrate")
    st, saved = load(tmp_path, {"modules": {"vrchat": {"speech_sounds": chat}}, "general": {"sound_effects": main}})
    assert st.s.general.sound_effects is main and "speech_sounds" not in saved["modules"]["vrchat"]
    told = caplog.text.count("the chatbox sounds were off; they follow the Sounds switch (general.sound_effects) now")
    assert told == (0 if chat else 1)                                            # once, and only for an install that had muted it


@pytest.mark.parametrize("frm,enabled,lang,want", [("ja", True, "en", "ja"), ("ja", False, "en", "en"), ("", True, "ko", "ko"),
                                                  ("ja", True, None, "ja"), ("ja", False, None, "en")])
def test_translate_from_is_the_speech_language_while_translating(tmp_path, frm, enabled, lang, want):
    v = {"translate_from": frm, "translate_enabled": enabled, **({} if lang is None else {"speech_language": lang})}
    st, saved = load(tmp_path, {"modules": {"vrchat": v, "enabled": {"vrchat": True}}})
    assert st.s.modules.section("vrchat").speech_language == want and "translate_from" not in saved["modules"]["vrchat"]


def test_vrchats_own_limits_are_fixed(tmp_path, caplog):
    from connor.modules.vrchat.chatbox import MAX_CHARS, MIN_INTERVAL_S
    caplog.set_level(logging.INFO, logger="connor.modules.migrate")
    gone = {"min_interval_s": 3.0, "max_chars": 80, "notify_sound": True, "translation_tag": False, "speech_idle_off_s": 30}
    st, saved = load(tmp_path, {"modules": {"vrchat": {**gone, "prefix": "> "}}})
    assert saved["modules"]["vrchat"]["prefix"] == "> " and not set(gone) & set(saved["modules"]["vrchat"])
    assert (MAX_CHARS, MIN_INTERVAL_S) == (144, 1.6)
    assert "modules.vrchat.max_chars was 80" in caplog.text and "modules.vrchat.notify_sound was True" in caplog.text


# ---------------------------------------------------------------- agents and Song ID
def test_hermes_coding_agent_and_song_id_values_are_fixed(tmp_path, caplog):
    from connor.modules.coding_agent.settings import IDLE_CLOSE_MINUTES as CODING_IDLE
    from connor.modules.hermes.settings import IDLE_CLOSE_MINUTES, MAX_RESULT_CHARS, NEW_SESSION_EVERY
    caplog.set_level(logging.INFO, logger="connor.modules.migrate")
    st, saved = load(tmp_path, {"modules": {
        "hermes": {"new_session_every": "week", "continue_when_done": False, "idle_close_minutes": 5, "max_result_chars": 999,
                   "spoken_notices": False, "wait_seconds": 7, "time_limit_minutes": 90},
        "coding_agent": {"idle_close_minutes": 2, "speak_progress": True, "max_session_minutes": 45},
        "song_id": {"listen_s": 9, "default_source": "mic", "shazam_host": "x.example"}}})
    mods = saved["modules"]
    assert {k: mods["hermes"][k] for k in ("wait_seconds", "time_limit_minutes")} == {"wait_seconds": 7, "time_limit_minutes": 90}
    assert not {"new_session_every", "continue_when_done", "idle_close_minutes", "max_result_chars", "spoken_notices"} & set(mods["hermes"])
    assert mods["coding_agent"]["max_session_minutes"] == 45 and not {"idle_close_minutes", "speak_progress"} & set(mods["coding_agent"])
    assert mods["song_id"] == {"shazam_host": "x.example"}
    assert (NEW_SESSION_EVERY, IDLE_CLOSE_MINUTES, MAX_RESULT_CHARS, CODING_IDLE) == ("day", 30, 4000, 30)
    assert "modules.song_id.default_source was 'mic'" in caplog.text and "modules.hermes.continue_when_done was False" in caplog.text


# ---------------------------------------------------------------- once, and the owner's shape
def test_a_step_runs_once_and_a_choice_made_afterwards_sticks(tmp_path):
    st, _ = load(tmp_path, {"llm": {"route_vision_to_smart": False}})
    assert st.s.llm.route_to_smart == "never"
    st.update({"llm": {"route_to_smart": "captures_and_pc"}, "overlay": {"caption": "said"}})
    again = SettingsStore(tmp_path / "settings.json")
    assert (again.s.llm.route_to_smart, again.s.overlay.caption) == ("captures_and_pc", "said")
    assert len(list(tmp_path.glob("settings.backup-*.json"))) == 1                # no second backup


REMOVED = {
    "general": {"timezone": "America/Chicago"},
    "llm": {"route_vision_to_smart": True, "route_pc_tasks_to_smart": True, "web_search": False, "web_fetch": True, "max_tokens": 4000, "tool_search": False},
    "stt": {"whisper_compute_type": "float16", "parakeet_threads": 2, "parakeet_gpu_preview_ms": 700, "webspeech_lang": "fr-FR",
            "max_utterance_s": 20, "min_speech_ms": 90, "continuous_idle_off_s": 4, "wake_follow_s": 2},
    "tts": {"elevenlabs_short_only": True, "elevenlabs_short_max_chars": 150, "fallback_to_azure": False},
    "vr": {"capture_pending_s": 15, "frame_aspect": "square"},
    "overlay": {"seconds": 20, "desktop_when_headset_off": False, "transcription": False, "transcription_vr": True, "reply": False, "reply_vr": True},
    "pc": {"steam_library_scan": False},
}


OWNER_SHAPE = {
    "general": {"timezone": "", "user_name": "Sam", "sound_effects": True},
    "llm": {"route_vision_to_smart": False, "route_pc_tasks_to_smart": False, "web_search": True, "web_fetch": True,
            "max_tokens": 8192, "tool_search": True, "web_search_max_uses": 2},
    "stt": {"engine": "parakeet_gpu", "whisper_compute_type": "int8_float16", "parakeet_threads": 4, "parakeet_gpu_preview": True,
            "parakeet_gpu_preview_ms": 1000, "webspeech_lang": "", "azure_language": "en-US", "max_utterance_s": 60.0,
            "min_speech_ms": 250, "continuous_idle_off_s": 0.0, "wake_follow_s": 6.0, "endpoint_silence_ms": 700,
            "barge_in": False, "barge_in_sensitivity": 0.4},
    "tts": {"elevenlabs_short_only": True, "elevenlabs_short_max_chars": 200, "fallback_to_azure": True, "volume": 0.3,
            "thinking_sound_delay_ms": 200},
    "vr": {"wrist_pitch_deg": -57.3, "wrist_yaw_deg": 113.7, "wrist_roll_deg": -127.3, "wrist_x_cm": 6.2, "wrist_y_cm": -1.2,
           "wrist_z_cm": 11.9, "popup_seconds": 6.0, "capture_pending_s": 120, "frame_aspect": "hands", "frame_inset": 0.17,
           "wrist_fade_min": 0.0, "popup_distance_m": 1.0, "gesture_capture": False},
    "overlay": {"enabled": True, "seconds": 8.0, "desktop_when_headset_off": True, "transcription": True, "transcription_vr": True,
                "reply": True, "reply_vr": True},
    "pc": {"allow_shell": True, "steam_library_scan": True},
    "modules": {"vrchat": {"min_interval_s": 1.6, "max_chars": 144, "notify_sound": False, "translation_tag": True,
                           "speech_idle_off_s": 120.0, "speech_pause_ms": 700, "translate_from": "", "speech_language": "en",
                           "speech_sounds": True, "chatbox_enabled": False, "clear_after_s": 10.0},
                "hermes": {"new_session_every": "day", "continue_when_done": True, "idle_close_minutes": 30,
                           "max_result_chars": 4000, "spoken_notices": True},
                "coding_agent": {"idle_close_minutes": 30, "speak_progress": False},
                "song_id": {"listen_s": 5.0, "default_source": "system"}},
}


def test_the_owners_shape_behaves_the_same(tmp_path, caplog):
    """Everything the owner's file holds for a cut setting is the fixed value already, and each merged pair keeps the one
    that was changed: routing off, the card time 6 s, the quota saver at 200 characters. Nothing is reported."""
    caplog.set_level(logging.INFO, logger="connor.modules.migrate")
    st, saved = load(tmp_path, json.loads(json.dumps(OWNER_SHAPE)))
    s = st.s
    assert (s.llm.route_to_smart, s.llm.web, s.vr.popup_seconds, s.tts.elevenlabs_max_chars, s.overlay.caption) == (
        "never", True, 6.0, 200, "said_reply")
    assert (s.llm.route_vision_to_smart, s.llm.route_pc_tasks_to_smart, s.llm.web_search, s.llm.web_fetch) == (False, False, True, True)
    assert (s.stt.endpoint_silence_ms, s.stt.azure_language, s.general.sound_effects) == (700, "en-US", True)
    assert (s.vr.wrist_pitch_deg, s.vr.wrist_yaw_deg, s.vr.wrist_roll_deg, s.vr.wrist_x_cm) == (-57.3, 113.7, -127.3, 6.2)
    assert (s.vr.frame_inset, s.vr.wrist_fade_min, s.vr.popup_distance_m, s.tts.thinking_sound_delay_ms) == (0.17, 0.0, 1.0, 200)
    assert (s.stt.barge_in_sensitivity, s.stt.barge_in, s.stt.parakeet_gpu_preview) == (0.4, False, True)
    assert s.modules.section("vrchat").clear_after_s == 10.0 and s.modules.section("vrchat").chatbox_enabled is False
    assert "is fixed at" not in caplog.text and "was " not in "".join(r.getMessage() for r in caplog.records if "settings:" in r.getMessage())
    left = {sec: sorted(set(REMOVED[sec]) & set(saved.get(sec, {}))) for sec in REMOVED}
    assert left == {sec: [] for sec in REMOVED}                                  # every cut key is gone from the owner's file


# ---------------------------------------------------------------- old files load
def test_a_file_with_every_removed_key_loads_without_a_bad_file_even_when_no_step_runs(tmp_path):
    """Pydantic ignores keys it doesn't know: a file written by the last version loads, step or no step."""
    p = tmp_path / "settings.json"
    p.write_text(json.dumps({**REMOVED, "modules": {"migrated": list(migrate.ALL_STEPS), "vrchat": {
        "min_interval_s": 2, "max_chars": 100, "notify_sound": True, "translation_tag": False, "speech_idle_off_s": 9,
        "speech_pause_ms": 300, "speech_sounds": False, "translate_from": "ja"},
        "hermes": {"new_session_every": "never", "continue_when_done": False, "idle_close_minutes": 1, "max_result_chars": 600,
                   "spoken_notices": False},
        "coding_agent": {"idle_close_minutes": 1, "speak_progress": True}, "song_id": {"listen_s": 9, "default_source": "mic"}}}),
                 encoding="utf-8")
    s = SettingsStore(p).s
    assert not p.with_suffix(".bad.json").exists() and s.llm.route_to_smart == "captures" and s.overlay.caption == "said_reply"
    assert "timezone" not in s.general.model_dump() and "max_tokens" not in s.llm.model_dump()


def test_a_file_with_every_removed_key_is_migrated_with_the_stated_mapping(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="connor.modules.migrate")
    st, saved = load(tmp_path, json.loads(json.dumps(REMOVED)))
    s = st.s
    assert (s.llm.route_to_smart, s.llm.web) == ("captures_and_pc", False)
    assert (s.stt.azure_language, s.tts.elevenlabs_max_chars, s.vr.popup_seconds, s.overlay.caption) == ("fr-FR", 150, 20.0, "said_reply")     # (the desktop caption was off, the headset's on with its reply)
    for sec, keys in REMOVED.items():
        left = set(keys) & set(saved.get(sec, {}))
        assert not left, (sec, left)
    assert "was " in caplog.text


def test_the_removed_models_have_no_leftover_fields():
    assert set(LLM.model_fields) >= {"route_to_smart", "web"} and not {"route_vision_to_smart", "route_pc_tasks_to_smart", "web_search",
                                                                      "web_fetch", "max_tokens", "tool_search"} & set(LLM.model_fields)
    assert not {"transcription", "transcription_vr", "reply", "reply_vr", "seconds", "desktop_when_headset_off"} & set(Overlay.model_fields)
    assert not {"capture_pending_s", "frame_aspect"} & set(VR.model_fields)
