"""The `advanced` marker on settings: what it does, and what it may never do. The rule the guard
rail keeps: safety, permission, privacy and confirmation settings stay in plain view. One exception,
the owner's explicit request: the Discord persona's safety switch (modules.discord.persona_safety)."""
from __future__ import annotations

import fnmatch
import json
import re
from pathlib import Path

import pytest

from connor import config
from connor.config import Settings, SettingsStore, advanced
from connor.modules.coding_agent.settings import CodingAgentSettings
from connor.modules.discord.settings import DiscordSettings
from connor.modules.hermes.settings import HermesSettings
from connor.modules.live_translation.settings import LiveTranslationSettings
from connor.modules.song_id.settings import SongIdSettings
from connor.modules.vrchat.settings import VRChatSettings

MODELS = {"coding_agent": CodingAgentSettings, "discord": DiscordSettings, "hermes": HermesSettings,
          "live_translation": LiveTranslationSettings, "song_id": SongIdSettings, "vrchat": VRChatSettings}
NEVER = ("allow_*", "*permission*", "*_policy", "confirm", "safe_search", "profanity", "*_enabled",
         "wake_prompt_engine", "wake_detector", "*per_hour*", "time_limit*", "max_session*", "*_min_gap_*")
RENDERER = Path(__file__).resolve().parents[2] / "app" / "renderer"


def core_props() -> dict[str, dict]:
    schema = Settings.model_json_schema()
    out = {}
    for name, prop in schema["properties"].items():
        ref = prop.get("$ref") or next((x["$ref"] for x in prop.get("allOf", []) if "$ref" in x), None)
        if ref:
            for key, p in schema["$defs"][ref.rsplit("/", 1)[1]].get("properties", {}).items():
                out[f"{name}.{key}"] = p
    return out


def module_props() -> dict[str, dict]:
    return {f"modules.{mid}.{key}": p for mid, model in MODELS.items()
            for key, p in model.model_json_schema()["properties"].items()}


def marked() -> dict[str, dict]:
    return {k: p for k, p in {**core_props(), **module_props()}.items() if p.get("advanced")}


def test_marked_keys_are_the_agreed_ones():
    assert sorted(marked()) == sorted([
        "llm.max_history_turns", "llm.route_to_smart", "llm.web_search_max_uses",
        "modules.discord.group_max_wait_s", "modules.discord.group_quiet_s", "modules.discord.persona_safety",
        "modules.discord.bridge_max_sends_per_hour", "modules.discord.burst_wait_s", "modules.discord.persona_effort",
        "modules.discord.persona_model", "modules.discord.persona_thinking", "modules.discord.reply_delay_s",
        "modules.hermes.home", "modules.hermes.profile", "modules.hermes.wait_seconds",
        "modules.live_translation.vr_subtitle_distance_m",
        "modules.song_id.shazam_host",
        "modules.vrchat.host", "modules.vrchat.port", "modules.vrchat.scroll_hold_s",
        "overlay.opacity", "overlay.transcription_seconds", "persona.auto_compile",
        "stt.barge_in_sensitivity", "stt.endpoint_silence_ms", "stt.wake_cutoff", "stt.whisper_device", "stt.whisper_model",
        "tools.image_provider", "tts.elevenlabs_model", "tts.pitch", "tts.thinking_sound_delay_ms",
        "vr.capture_default_prompt", "vr.frame_inset", "vr.gesture_hold_ms", "vr.wrist_fade_min"])      # (vr.popup_distance_m moved to the VR tab with the other placement sliders)


def test_every_marked_field_can_be_drawn():
    for key, p in marked().items():
        assert p.get("group") and p.get("title") and p.get("description"), key
        assert "default" in p, key
        if "enum" in p:
            assert set(p.get("labels", {})) == set(p["enum"]), f"{key}: a raw value would show"


def test_defaults_did_not_change():
    s = Settings()
    assert (s.llm.max_history_turns, s.llm.web_search_max_uses, s.llm.route_to_smart) == (16, 2, "captures")
    assert s.stt.whisper_device == "cuda" and (s.stt.whisper_model, s.stt.barge_in_sensitivity) == ("large-v3-turbo", 0.5)
    assert s.stt.endpoint_silence_ms == 700 and s.stt.wake_cutoff == 0.9
    assert (s.tts.pitch, s.tts.thinking_sound_delay_ms, s.tts.elevenlabs_model, s.tts.elevenlabs_max_chars) == (
        "+0%", 900, "eleven_flash_v2_5", 0)
    assert (s.vr.gesture_hold_ms, s.vr.frame_inset, s.vr.wrist_fade_min, s.vr.popup_distance_m, s.vr.popup_seconds) == (
        900, 0.12, 0.1, 0.8, 8.0)
    assert (s.overlay.opacity, s.overlay.caption, s.tools.image_provider) == (1.0, "said_reply", "ddg")
    v = VRChatSettings()
    assert (v.host, v.port, v.scroll_hold_s) == ("127.0.0.1", 9000, 3.0)
    h = HermesSettings()
    assert (h.home, h.profile, h.wait_seconds) == ("", "", 20)        # profile: Hermes's default one (was "connor", which a friend's Hermes doesn't have)
    assert SongIdSettings().shazam_host == "shazam.p.rapidapi.com"
    # the values that are fixed now, with the old settings' defaults (each was never changed on the owner's install)
    assert (s.llm.max_tokens, s.llm.web_search, s.llm.web_fetch, s.llm.tool_search, s.general.timezone) == (8192, True, True, True, "")
    assert (s.llm.route_vision_to_smart, s.llm.route_pc_tasks_to_smart) == (True, False)
    d = DiscordSettings()
    assert (d.group_quiet_s, d.group_max_wait_s) == (45.0, 180.0)


# At the owner's request the background Discord client's own sends-per-hour cap is tuning, in Advanced. It is the
# only per-hour setting left (the persona's quiet hours and reply caps are gone), so it is named here and nothing else.
OWNER_ALLOWED = ("modules.discord.bridge_max_sends_per_hour",)


def test_a_safety_setting_can_never_be_advanced():
    for key, _ in marked().items():
        if key in OWNER_ALLOWED:
            continue
        name = key.rsplit(".", 1)[1]
        hit = [p for p in NEVER if fnmatch.fnmatch(name, p)]
        assert not hit, f"{key} matches {hit}: it has to stay in plain view"


def test_persona_safety_is_the_owners_one_exception():
    """The owner asked for the Discord persona's safety switch in Advanced, explicitly. It is the
    only safety setting there, and it's drawn with its own names, Safe mode by default."""
    p = marked()["modules.discord.persona_safety"]
    assert (p["group"], p["title"], p["default"]) == ("Discord persona", "Persona safety", "safe")
    assert p["labels"] == {"safe": "Safe mode", "unfiltered": "Unfiltered"} and p["enum"] == ["safe", "unfiltered"]
    assert "30 minutes" in p["description"] and "dark humour" in p["description"]
    assert DiscordSettings().persona_safety == "safe"
    safety = [k for k in marked() if "safe" in k.rsplit(".", 1)[1]]
    assert safety == ["modules.discord.persona_safety"]


def test_the_guard_rail_can_fail():
    assert any(fnmatch.fnmatch("allow_terminal", p) for p in NEVER)
    assert any(fnmatch.fnmatch("permission_policy", p) for p in NEVER)
    assert any(fnmatch.fnmatch("group_max_per_hour", p) for p in NEVER)         # (a made-up name: the pattern still bites)
    assert [k for k in marked() if any(fnmatch.fnmatch(k.rsplit(".", 1)[1], p) for p in NEVER)] == list(OWNER_ALLOWED)


def test_core_limits_never_fail_a_saved_file(tmp_path):
    """ui_min / ui_max only reach the control: one out-of-range value in a core section would
    otherwise send the whole settings file to settings.bad.json."""
    p = tmp_path / "settings.json"
    p.write_text(json.dumps({"llm": {"web_search_max_uses": 50, "max_history_turns": 900},
                             "stt": {"endpoint_silence_ms": 50, "barge_in_sensitivity": 3.0},
                             "vr": {"frame_inset": 0.9, "wrist_fade_min": 0.9, "gesture_hold_ms": 99999, "popup_distance_m": 9.0},
                             "tts": {"thinking_sound_delay_ms": 99999}, "general": {"user_name": "Sam"}}), encoding="utf-8")
    s = SettingsStore(p).s
    assert not (tmp_path / "settings.bad.json").exists()
    assert (s.llm.web_search_max_uses, s.stt.endpoint_silence_ms, s.vr.frame_inset) == (50, 50, 0.9)
    assert (s.stt.barge_in_sensitivity, s.vr.gesture_hold_ms, s.tts.thinking_sound_delay_ms) == (3.0, 99999, 99999)
    assert s.general.user_name == "Sam"


def test_advanced_helper_passes_only_the_extras():
    from pydantic import BaseModel

    class M(BaseModel):
        a: int = advanced(3, group="G", title="A", description="d", ui_min=1, ge=0)
    p = M.model_json_schema()["properties"]["a"]
    assert p["advanced"] is True and p["group"] == "G" and p["ui_min"] == 1 and p["minimum"] == 0
    assert "labels" not in p


def test_user_module_marker_needs_no_helper():
    """What a user module writes itself: the renderer only looks at the schema."""
    from pydantic import BaseModel, Field

    class M(BaseModel):
        x: int = Field(1, title="X", json_schema_extra={"advanced": True, "group": "Mine"})
    p = M.model_json_schema()["properties"]["x"]
    assert p["advanced"] is True and p["group"] == "Mine"


# ---------------------------------------------------------------- one setting, one writer
def renderer_source() -> dict[Path, str]:
    return {p: p.read_text(encoding="utf-8") for p in RENDERER.rglob("*.js")
            if p.name not in ("demo.js", "demo_schema.js", "advanced.js")}


@pytest.mark.parametrize("key", sorted(marked()))
def test_marked_key_has_no_second_control(key):
    """A marked key is drawn by the Advanced tab alone. A module file names a key without its
    `modules.<id>.` prefix, so the short form counts there."""
    parts = key.split(".")
    for path, text in renderer_source().items():
        assert f"'{key}'" not in text and f"`{key}`" not in text, f"{key} still has a control in {path.name}"
        if parts[0] == "modules" and path.name == f"{parts[1]}.js":
            short = parts[2]
            found = re.search(rf"(?:m\.bind\(\w+, |num\(|select\([^)]*, |form\(\[[^\]]*)'{short}'", text)
            assert not found, f"{key} still has a control in {path.name}"


def test_tab_order_and_labels():
    app = (RENDERER / "app.js").read_text(encoding="utf-8")
    assert "const FRONT_TABS = [chatTab, memoryTab, voiceTab, vrTab, overlayTab];" in app
    assert "const BACK_TABS = [modulesTab, generalTab, keysTab, advancedTab, logTab];" in app
    assert "const TABS = [...FRONT_TABS, personasTab, ...MODULE_TABS, ...BACK_TABS];" in app
    setup = (RENDERER / "modules" / "discord-persona-tab.js").read_text(encoding="utf-8")
    assert "id: 'persona'" in setup and "label: 'Discord'," in setup           # the id stays, the label is Discord
    assert "tabs: [personaTab]," in (RENDERER / "modules" / "discord.js").read_text(encoding="utf-8")


def test_bindings_moved_into_advanced_and_links_follow():
    assert not (RENDERER / "tabs" / "bindings.js").exists()
    assert "bindingsBox(ctx)" in (RENDERER / "tabs" / "advanced.js").read_text(encoding="utf-8")
    assert "bindings: ['advanced', 'bindings']" in (RENDERER / "app.js").read_text(encoding="utf-8")
    main = (RENDERER.parent / "main" / "main.js").read_text(encoding="utf-8")
    fallback = re.search(r"const TABS = \[(.*)\];", main).group(1)
    assert "'bindings'" not in fallback and "'discord'" not in fallback
    for path, text in renderer_source().items():
        assert "Bindings tab" not in text, path.name      # (Discord is a tab again: the old Discord Setup, under its id "persona")


def test_talk_mode_stays_in_plain_view():
    """The owner uses it daily: the Voice tab, not Advanced, and not with the shortcuts."""
    assert not core_props()["hotkeys.talk_mode"].get("advanced")
    bindings = (RENDERER / "bindings.js").read_text(encoding="utf-8")
    assert "talk_mode" not in bindings
    writers = [p.name for p, t in renderer_source().items() if "bindSetting(store, wMode, 'hotkeys.talk_mode')" in t]
    assert writers == ["voice.js"]


def test_the_chatbox_hotkey_has_one_recorder():
    assert "hotkey.record" not in (RENDERER / "modules" / "vrchat.js").read_text(encoding="utf-8")
    recorders = [p.name for p, t in renderer_source().items() if "'hotkey.record.start'" in t]
    assert recorders == ["bindings.js"]


def test_general_persona_has_one_editor():
    """The Connor profile's master in the Personas tab, through personas.save. Nothing binds it."""
    for path, text in renderer_source().items():
        assert "general.persona" not in re.sub(r"(?m)^\s*//.*$", "", text), path.name
    general = (RENDERER / "tabs" / "general.js").read_text(encoding="utf-8")
    assert "'general.user_name'" in general and "'general.assistant_name'" in general


def test_demo_schema_is_current():
    """demo_schema.js is generated from the real models, so a screenshot shows real titles."""
    from connor.demo_schema import render
    assert (RENDERER / "demo_schema.js").read_text(encoding="utf-8") == render(), \
        "run core\\.venv\\Scripts\\python scripts\\make_demo_schema.py"


def test_config_exports_advanced():
    assert config.advanced is advanced
