"""Settings migration into settings.modules.<id>: backup first, values moved, the user's current
features stay on, idempotent. The fixture is a sanitized copy of a real pre-modules settings.json."""
from __future__ import annotations

import json
import shutil
from pathlib import Path

from connor.config import SettingsStore
from connor.modules import migrate

FIXTURE = Path(__file__).parent / "fixtures" / "settings_legacy.json"


def load(tmp_path) -> tuple[SettingsStore, dict]:
    p = tmp_path / "settings.json"
    shutil.copy(FIXTURE, p)
    return SettingsStore(p), json.loads(FIXTURE.read_text(encoding="utf-8"))


def backups(tmp_path):
    return sorted(tmp_path.glob("settings.backup-*.json"))


def test_backup_written_first_and_untouched(tmp_path):
    store, old = load(tmp_path)
    b = backups(tmp_path)
    assert len(b) == 1
    assert json.loads(b[0].read_text(encoding="utf-8")) == old          # the original, byte for byte
    saved = json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))
    assert saved["modules"]["migrated"] == migrate.ALL_STEPS


def test_idempotent(tmp_path):
    store, _ = load(tmp_path)
    first = store.s.model_dump()
    again = SettingsStore(tmp_path / "settings.json")
    assert again.s.model_dump() == first
    assert len(backups(tmp_path)) == 1                                   # no second backup


def test_core_sections_untouched(tmp_path):
    store, old = load(tmp_path)
    s = store.s
    assert s.general.user_name == old["general"]["user_name"]
    assert s.stt.engine == "webspeech" and s.stt.listen_device == old["stt"]["listen_device"]
    assert s.tts.volume == 0.3 and s.hotkeys.talk_mode == "wake" and s.vr.panel_hand == "right"


def test_vrchat_moved_and_off(tmp_path):
    store, old = load(tmp_path)
    s = store.s
    v = s.modules.section("vrchat")
    assert s.modules.enabled["vrchat"] is False                          # chatbox was off
    assert v.chatbox_enabled is True                                     # turning the module on = chatbox on
    assert (v.show_typing, v.clear_after_s) == (False, 10.0)
    assert not hasattr(v, "max_chars")                                   # 144, VRChat's own limit: not a setting any more
    assert "vrchat" not in json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))


def test_vrchat_on_stays_on(tmp_path):
    raw = json.loads(FIXTURE.read_text(encoding="utf-8"))
    raw["vrchat"]["chatbox_enabled"] = True
    raw["vrchat"]["prefix"] = "> "
    p = tmp_path / "settings.json"
    p.write_text(json.dumps(raw), encoding="utf-8")
    s = SettingsStore(p).s
    assert s.modules.enabled["vrchat"] is True and s.modules.section("vrchat").prefix == "> "


def foobar_entry(s):
    return next(x for x in s.modules.section("mcp_servers").servers if x.integration == "foobar2000")


def test_music_and_song_id_moved(tmp_path):
    store, old = load(tmp_path)
    s = store.s
    assert s.modules.enabled["mcp_servers"] is True and s.modules.enabled["song_id"] is True
    assert "music_foobar" not in s.modules.enabled
    m = foobar_entry(s)
    assert (m.name, m.url, m.transport, m.enabled, m.confirm) == ("foobar2000", "http://localhost:9910/sse", "sse", True, "all")
    assert m.integration_settings == {"playlist": "Connor", "autostart": True}
    sid = s.modules.section("song_id")
    assert sid.shazam_host == "shazam.p.rapidapi.com"                    # its listen time and fallback source are fixed now
    saved = json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))
    assert saved["modules"]["song_id"] == {"shazam_host": "shazam.p.rapidapi.com"}
    assert "music" not in saved and "shazam_host" not in saved["tools"]
    assert saved["tools"]["image_provider"] == "ddg" and saved["tools"]["safe_search"] is False


def test_music_off_stays_off(tmp_path):
    raw = json.loads(FIXTURE.read_text(encoding="utf-8"))
    raw["music"]["foobar_enabled"] = False
    raw["music"]["foobar_playlist"] = "Mine"
    raw["tools"]["music_listen_s"] = 8
    p = tmp_path / "settings.json"
    p.write_text(json.dumps(raw), encoding="utf-8")
    s = SettingsStore(p).s
    assert "mcp_servers" not in s.modules.enabled                          # stays at its default (off)
    m = foobar_entry(s)
    assert m.enabled is False and m.integration_settings["playlist"] == "Mine"
    assert not hasattr(s.modules.section("song_id"), "listen_s")         # moved into the module, then fixed at 5 s (ux3c_agents)


def test_live_translation_subtitle_settings_moved(tmp_path):
    raw = json.loads(FIXTURE.read_text(encoding="utf-8"))
    raw["vr"].update(subtitles=False, subtitle_distance_m=1.4, subtitle_size="large")
    p = tmp_path / "settings.json"
    p.write_text(json.dumps(raw), encoding="utf-8")
    s = SettingsStore(p).s
    lt = s.modules.section("live_translation")
    assert s.modules.enabled["live_translation"] is True
    assert (lt.vr_subtitles, lt.vr_subtitle_distance_m, lt.vr_subtitle_size) == (False, 1.4, "large")
    assert s.vr.popup_seconds == 4.0                                     # the rest of vr is untouched
    assert "subtitles" not in json.loads(p.read_text(encoding="utf-8"))["vr"]


def test_discord_moved_with_pc_keys(tmp_path):
    store, old = load(tmp_path)
    s = store.s
    d = s.modules.section("discord")
    assert s.modules.enabled["discord"] is True                          # sending was allowed
    assert [f.name for f in d.friends] == ["alice", "Bob", "carol.k", "DaveTwo"]
    assert d.friends[1].notes == old["discord"]["friends"][1]["notes"] and d.friends[0].auto_reply is True
    assert d.send_enabled is True and not hasattr(d, "image_soft_send")
    # the image soft send moved to confirm, and merged with the messages row: messages asked, so the row asks
    assert (s.confirm.discord_sends.mode, s.confirm.soft_s) == ("ask", 5.0)
    assert (d.persona_effort, d.persona_thinking, d.self_names) == ("high", True, ["Sam", "sam123"])
    saved = json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))
    # the draft settings are dropped, not carried: this owner-shaped copy had drafts off, and so it stays
    assert not {"draft_when_not_auto", "speak_drafts", "auto_min_confidence"} & set(saved["modules"]["discord"])
    assert not hasattr(d, "speak_drafts") and not hasattr(d, "draft_when_not_auto")
    assert d.friend_notice_seen is True                                  # it has friends: no first-friend notice
    assert "discord" not in saved and "discord_enabled" not in saved["pc"]
    assert saved["pc"] == {"allow_shell": True}                          # the Steam scan is always on now


def test_discord_off_when_nothing_was_on(tmp_path):
    raw = json.loads(FIXTURE.read_text(encoding="utf-8"))
    raw["pc"]["discord_enabled"] = False
    p = tmp_path / "settings.json"
    p.write_text(json.dumps(raw), encoding="utf-8")
    s = SettingsStore(p).s
    assert s.modules.enabled["discord"] is False and s.modules.section("discord").send_enabled is False
    raw["discord"]["bridge"] = "background"
    p.write_text(json.dumps(raw), encoding="utf-8")
    assert SettingsStore(p).s.modules.enabled["discord"] is True         # the background client autostarted


def test_all_features_land_in_their_modules(tmp_path):
    store, _ = load(tmp_path)
    en = store.s.modules.enabled
    assert en == {"vrchat": False, "song_id": True, "live_translation": True, "discord": True, "mcp_servers": True}


def test_fresh_install_marks_steps_done(tmp_path):
    store = SettingsStore(tmp_path / "settings.json")
    assert store.s.modules.migrated == migrate.ALL_STEPS
    assert not backups(tmp_path)


def test_failed_step_is_retried_and_other_steps_apply(tmp_path, monkeypatch):
    calls = []

    def boom(raw):
        calls.append(1)
        raise RuntimeError("x")
    monkeypatch.setitem(migrate.STEPS, "zz_test", boom)
    monkeypatch.setattr(migrate, "ALL_STEPS", migrate.ALL_STEPS + ["zz_test"])
    store, _ = load(tmp_path)
    assert calls and "zz_test" not in store.s.modules.migrated
    assert "vrchat" in store.s.modules.migrated


# --------------------------------------------------------------------------- from the first modules release
V1 = Path(__file__).parent / "fixtures" / "settings_modules_v1.json"


def load_v1(tmp_path, edit=None):
    raw = json.loads(V1.read_text(encoding="utf-8"))
    if edit:
        edit(raw)
    p = tmp_path / "settings.json"
    p.write_text(json.dumps(raw), encoding="utf-8")
    return SettingsStore(p), raw


def test_music_module_becomes_an_mcp_server_entry(tmp_path):
    """The shape a running install has today (5 steps done, modules.music_foobar): only the new
    step runs, after a backup; the module is gone and mcp_servers is on."""
    def edit(raw):
        raw["modules"]["music_foobar"].update(foobar_url="http://127.0.0.1:9911/sse", foobar_playlist="Queue",
                                              autostart_foobar=False)
        raw["modules"]["mcp_servers"]["servers"] = [{"name": "notes", "url": "http://127.0.0.1:8810/mcp"}]
    store, raw = load_v1(tmp_path, edit)
    b = backups(tmp_path)
    assert len(b) == 1 and json.loads(b[0].read_text(encoding="utf-8")) == raw
    s = store.s
    assert s.modules.migrated == migrate.ALL_STEPS
    assert s.modules.enabled == {"vrchat": False, "song_id": True, "live_translation": True, "discord": True,
                                 "markets": True, "mcp_servers": True}
    servers = s.modules.section("mcp_servers").servers
    assert [x.name for x in servers] == ["notes", "foobar2000"]          # the user's own entry is kept
    m = servers[1]
    assert (m.url, m.transport, m.enabled, m.integration) == ("http://127.0.0.1:9911/sse", "sse", True, "foobar2000")
    assert m.integration_settings == {"playlist": "Queue", "autostart": False}
    saved = json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))
    assert "music_foobar" not in saved["modules"] and "music_foobar" not in saved["modules"]["enabled"]
    disc = saved["modules"]["discord"]
    assert [f.pop("prefix") for f in disc["friends"]] == [""] * len(disc["friends"])   # a newer setting's default
    assert [f.pop("profile") for f in disc["friends"]] == [""] * len(disc["friends"])  # and another
    assert all("detail" not in f for f in disc["friends"])               # a friend has no Detail now: it is the voice's (Voices tab)
    assert disc.pop("surface") == {"profile": "me", "detail": "full", "examples": 8, "anchors": 3,   # and today's voice
                                   "strength": "full", "name_mode": "keep", "note": ""}
    assert {k: disc.pop(k) for k in ("groups", "self_aliases", "group_quiet_s", "group_max_wait_s",   # group DMs: none
                                     "group_min_gap_s")} == {
        "groups": [], "self_aliases": [], "group_quiet_s": 45.0, "group_max_wait_s": 180.0, "group_min_gap_s": 180.0}
    assert disc.pop("persona_safety") == "safe"                          # a newer setting: careful by default
    assert disc.pop("bridge_build") == "stable"                          # and today's background client
    assert disc.pop("persona_provider") == ""                            # and the persona follows Fast's provider
    assert disc.pop("persona_build_effort") == "normal"                  # and Build from messages starts on Normal (a new setting)
    # everything else untouched, but for the one dead key, the image soft send (now the Discord sends row)
    # and the draft wait (now the Ask wait)
    # and the three draft settings (a friend without auto-reply isn't answered now)
    assert disc.pop("friend_notice_seen") is True                        # it has friends: no first-friend notice
    moved = ("bridge_send_cap_v", "image_soft_send", "image_soft_send_s", "draft_confirm_timeout_s",
             "draft_when_not_auto", "speak_drafts", "auto_min_confidence",
             "quiet_hours", "max_auto_replies_per_hour")                  # and the two reply limits
    assert disc == {k: v for k, v in raw["modules"]["discord"].items() if k not in moved}
    assert saved["confirm"]["discord_sends"] == {"mode": "ask"} and saved["confirm"]["soft_s"] == 5.0
    assert set(saved["confirm"]) == {"ask_timeout_s", "soft_s", "pc_commands", "discord_sends"}
    vr_cut = ("min_interval_s", "max_chars", "notify_sound", "translation_tag")     # fixed at VRChat's limits (ux3c_vrchat)
    assert {k: v for k, v in raw["modules"]["vrchat"].items() if k not in vr_cut}.items() <= saved["modules"]["vrchat"].items()   # (new fields get defaults)
    assert not set(vr_cut) & set(saved["modules"]["vrchat"])
    assert saved["modules"]["vrchat"]["speech_enabled"] is False and saved["modules"]["vrchat"]["speech_hotkey"] == ""
    stt_cut = ("whisper_compute_type", "max_utterance_s", "min_speech_ms", "continuous_idle_off_s", "wake_follow_s",
               "webspeech_lang")                                                      # fixed or merged (ux3c_speech)
    assert saved["stt"] == {**{k: v for k, v in raw["stt"].items() if k not in stt_cut},
                            "wake_detector": "transcription", "wake_cutoff": 0.9,     # newer settings' defaults
                            "parakeet_gpu_preview": False}
    assert saved["tts"]["elevenlabs_max_chars"] == 200                                # short_only on with 200: one number
    assert not {"elevenlabs_short_only", "elevenlabs_short_max_chars", "fallback_to_azure"} & set(saved["tts"])
    assert saved["llm"]["route_to_smart"] == "captures" and saved["llm"]["web"] is True and "max_tokens" not in saved["llm"]
    assert (saved["vr"]["popup_seconds"], "capture_pending_s" in saved["vr"]) == (4.0, False)   # the headset's card time stays
    again = SettingsStore(tmp_path / "settings.json")                    # idempotent, no second backup
    assert again.s.model_dump() == s.model_dump() and len(backups(tmp_path)) == 1


# --------------------------------------------------------------------------- the two dead keys
def current_file(tmp_path, tools=None, stt=None, cap=True):
    """The shape before that step: every earlier step done, the two old keys still in the file."""
    raw = {"general": {"user_name": "Sam"}, "tools": {"image_provider": "brave", **(tools or {})},
           "stt": {"engine": "azure", **(stt or {})},
           "modules": {"migrated": migrate.ALL_STEPS[:migrate.ALL_STEPS.index("remove_dead_keys")],
                       "enabled": {"discord": True},
                       "discord": {"burst_wait_s": 4.0, "bridge_max_sends_per_hour": 12,
                                   **({"bridge_send_cap_v": 1} if cap else {})},
                       "focus_timer": {"minutes": 25, "announce": True}}}
    p = tmp_path / "settings.json"
    p.write_text(json.dumps(raw), encoding="utf-8")
    return p, raw


def test_dead_keys_leave_after_a_backup(tmp_path):
    p, raw = current_file(tmp_path, tools={"music_device": None})
    s = SettingsStore(p).s
    b = backups(tmp_path)
    assert len(b) == 1 and json.loads(b[0].read_text(encoding="utf-8")) == raw       # the old file, whole
    saved = json.loads(p.read_text(encoding="utf-8"))
    assert "music_device" not in saved["tools"] and "bridge_send_cap_v" not in saved["modules"]["discord"]
    assert s.modules.migrated == migrate.ALL_STEPS
    assert saved["tools"]["image_provider"] == "brave" and saved["general"]["user_name"] == "Sam"
    assert saved["stt"]["engine"] == "azure" and saved["modules"]["discord"]["burst_wait_s"] == 4.0
    assert saved["modules"]["discord"]["bridge_max_sends_per_hour"] == 12
    assert saved["modules"]["focus_timer"] == {"minutes": 25, "announce": True}      # an absent module's data stays


def test_dead_keys_step_is_safe_to_run_twice(tmp_path):
    p, _ = current_file(tmp_path, tools={"music_device": "loopback:Old"})
    first = SettingsStore(p).s.model_dump()
    text = p.read_text(encoding="utf-8")
    again = SettingsStore(p)
    assert again.s.model_dump() == first and p.read_text(encoding="utf-8") == text
    assert len(backups(tmp_path)) == 1                                   # no second backup
    raw = json.loads(text)                                               # and the step itself, by hand
    before = json.loads(text)
    migrate.STEPS["remove_dead_keys"](raw)
    migrate.STEPS["remove_dead_keys"](raw)
    assert raw == before


def test_old_music_device_moves_to_listen_device(tmp_path):
    p, _ = current_file(tmp_path, tools={"music_device": "loopback:Mixer Input"})
    assert SettingsStore(p).s.stt.listen_device == "loopback:Mixer Input"


def test_listen_device_wins_over_the_old_key(tmp_path):
    p, _ = current_file(tmp_path, tools={"music_device": "loopback:Old"}, stt={"listen_device": "input:Bus B1"})
    assert SettingsStore(p).s.stt.listen_device == "input:Bus B1"


def test_blank_old_device_changes_nothing(tmp_path):
    p, _ = current_file(tmp_path, tools={"music_device": "  "})
    assert SettingsStore(p).s.stt.listen_device is None


def test_no_old_keys_is_fine(tmp_path):
    p, _ = current_file(tmp_path, cap=False)
    s = SettingsStore(p).s
    assert s.modules.migrated == migrate.ALL_STEPS and s.modules.section("discord").bridge_max_sends_per_hour == 12


def test_step_copes_with_odd_files():
    for raw in ({}, {"tools": None, "modules": None}, {"tools": {"music_device": "x"}, "stt": None},
                {"modules": {"discord": None}}):
        migrate.STEPS["remove_dead_keys"](raw)
    raw = {"tools": {"music_device": "x"}, "stt": None}
    migrate.STEPS["remove_dead_keys"](raw)
    assert raw["stt"] == {"listen_device": "x"}


def test_the_old_30_cap_is_still_reset_from_a_pre_module_file(tmp_path):
    """_migrate_raw's marker comes along with the discord step, and the new step takes it out."""
    p = tmp_path / "settings.json"
    p.write_text(json.dumps({"discord": {"bridge_max_sends_per_hour": 30}}), encoding="utf-8")
    d = SettingsStore(p).s.modules.section("discord")
    assert d.bridge_max_sends_per_hour == 0
    assert "bridge_send_cap_v" not in json.loads(p.read_text(encoding="utf-8"))["modules"]["discord"]


def test_music_module_off_and_name_taken(tmp_path):
    def edit(raw):
        raw["modules"]["enabled"]["music_foobar"] = False
        raw["modules"]["mcp_servers"]["servers"] = [{"name": "foobar2000", "url": "http://127.0.0.1:1/mcp"}]
    store, _ = load_v1(tmp_path, edit)
    s = store.s
    assert "mcp_servers" not in s.modules.enabled
    names = [(x.name, x.integration, x.enabled) for x in s.modules.section("mcp_servers").servers]
    assert names == [("foobar2000", "", True), ("foobar2000_2", "foobar2000", False)]


def test_music_step_skips_installs_without_the_music_module(tmp_path):
    def edit(raw):
        raw["modules"].pop("music_foobar")
        raw["modules"]["enabled"].pop("music_foobar")
    store, _ = load_v1(tmp_path, edit)
    assert store.s.modules.section("mcp_servers").servers == []
    assert "mcp_servers" not in store.s.modules.enabled


# --------------------------------------------------------------------------- drafts removed, first-friend notice
def drafts_file(tmp_path, disc=None, confirm=None, upto="discord_drafts_removed"):
    """A file as it is before the two steps (every earlier step done), with the draft settings in it."""
    raw = {"general": {"user_name": "Sam"},
           "modules": {"migrated": migrate.ALL_STEPS[:migrate.ALL_STEPS.index(upto)], "enabled": {"discord": True},
                       "discord": {"burst_wait_s": 4.0, **(disc or {})}}}
    if confirm is not None:
        raw["confirm"] = confirm
    p = tmp_path / "settings.json"
    p.write_text(json.dumps(raw), encoding="utf-8")
    return p, raw


GONE = ("draft_when_not_auto", "speak_drafts", "auto_min_confidence")


def test_the_draft_settings_are_dropped_once_after_a_backup(tmp_path):
    p, raw = drafts_file(tmp_path, {"draft_when_not_auto": True, "speak_drafts": False, "auto_min_confidence": 0.9},
                         {"discord_drafts": {"mode": "soft"}, "discord_sends": {"mode": "never"}, "soft_s": 7.0})
    s = SettingsStore(p).s
    b = backups(tmp_path)
    assert len(b) == 1 and json.loads(b[0].read_text(encoding="utf-8")) == raw       # the old file, whole
    saved = json.loads(p.read_text(encoding="utf-8"))
    assert not set(GONE) & set(saved["modules"]["discord"]) and "discord_drafts" not in saved["confirm"]
    assert saved["modules"]["discord"]["burst_wait_s"] == 4.0                          # the rest stays
    assert saved["confirm"]["discord_sends"] == {"mode": "never"} and saved["confirm"]["soft_s"] == 7.0
    assert s.modules.migrated == migrate.ALL_STEPS
    text = p.read_text(encoding="utf-8")
    again = SettingsStore(p)                                                        # a second start changes nothing
    assert again.s.model_dump() == s.model_dump() and p.read_text(encoding="utf-8") == text
    assert len(backups(tmp_path)) == 1


def test_the_owners_shaped_file_behaves_the_same_without_the_draft_settings(tmp_path):
    """Drafts were off here (draft_when_not_auto and speak_drafts false), and a friend without auto-reply is
    not answered now: the same thing the owner had, with nothing carried over."""
    p, _ = drafts_file(tmp_path, {"draft_when_not_auto": False, "speak_drafts": False, "persona_enabled": False,
                                  "friends": [{"name": "alice", "auto_reply": True}, {"name": "bob"}]})
    d = SettingsStore(p).s.modules.section("discord")
    assert [(f.name, f.auto_reply) for f in d.friends] == [("alice", True), ("bob", False)]
    assert not any(hasattr(d, k) for k in GONE)
    assert d.friend_notice_seen is True                                              # it has friends already


def test_the_drop_step_copes_with_odd_files_and_runs_twice():
    for raw in ({}, {"modules": None}, {"modules": {"discord": None}, "confirm": None}, {"confirm": {"discord_drafts": 5}}):
        migrate.STEPS["discord_drafts_removed"](raw)
    raw = {"modules": {"discord": {"speak_drafts": True, "burst_wait_s": 4.0}}, "confirm": {"discord_drafts": {"mode": "ask"}}}
    migrate.STEPS["discord_drafts_removed"](raw)
    once = json.loads(json.dumps(raw))
    migrate.STEPS["discord_drafts_removed"](raw)
    assert raw == once == {"modules": {"discord": {"burst_wait_s": 4.0}}, "confirm": {}}


def test_a_fresh_install_has_no_draft_settings_and_has_not_seen_the_notice(tmp_path):
    p = tmp_path / "settings.json"
    s = SettingsStore(p).s
    d = s.modules.section("discord")
    assert s.modules.migrated == migrate.ALL_STEPS and not backups(tmp_path)         # every step marked, none run
    assert d.friend_notice_seen is False and d.friends == [] and d.persona_enabled is False
    assert not any(hasattr(d, k) for k in GONE) and not hasattr(s.confirm, "discord_drafts")


def seen_after(tmp_path, disc):
    p, _ = drafts_file(tmp_path, disc, upto="discord_friend_notice")
    return SettingsStore(p).s.modules.section("discord").friend_notice_seen


def test_the_notice_counts_as_seen_when_friends_or_the_persona_were_already_there(tmp_path):
    (tmp_path / "a").mkdir(), (tmp_path / "b").mkdir(), (tmp_path / "c").mkdir(), (tmp_path / "d").mkdir()
    assert seen_after(tmp_path / "a", {"friends": [{"name": "alice"}]}) is True
    assert seen_after(tmp_path / "b", {"persona_enabled": True}) is True
    assert seen_after(tmp_path / "c", {}) is False                                   # an install that never added a friend
    assert seen_after(tmp_path / "d", {"friends": [{"name": "alice"}], "friend_notice_seen": False}) is False   # a saved value wins


# --------------------------------------------------------------------------- no quiet hours, no hourly cap on replies
LIMITS = ("quiet_hours", "max_auto_replies_per_hour", "group_max_per_hour")


def test_the_reply_limits_are_dropped_once_after_a_backup_and_the_sends_cap_stays(tmp_path):
    p, raw = drafts_file(tmp_path, {"quiet_hours": "01:00-08:00", "max_auto_replies_per_hour": 6, "group_max_per_hour": 2,
                                    "bridge_max_sends_per_hour": 12, "reply_delay_s": [3, 9], "group_min_gap_s": 60.0},
                         upto="discord_no_reply_limits")
    s = SettingsStore(p).s
    b = backups(tmp_path)
    assert len(b) == 1 and json.loads(b[0].read_text(encoding="utf-8")) == raw       # the old file, whole
    saved = json.loads(p.read_text(encoding="utf-8"))["modules"]["discord"]
    assert not set(LIMITS) & set(saved)
    assert saved["bridge_max_sends_per_hour"] == 12 and saved["reply_delay_s"] == [3, 9] and saved["group_min_gap_s"] == 60.0
    d = s.modules.section("discord")
    assert not any(hasattr(d, k) for k in LIMITS) and d.bridge_max_sends_per_hour == 12 and d.reply_delay_s == (3, 9)
    assert s.modules.migrated == migrate.ALL_STEPS
    text = p.read_text(encoding="utf-8")
    again = SettingsStore(p)                                                         # a second start changes nothing
    assert again.s.model_dump() == s.model_dump() and p.read_text(encoding="utf-8") == text and len(backups(tmp_path)) == 1


def test_the_owners_shaped_file_loses_nothing_it_set(tmp_path):
    """The owner never set them: quiet hours empty, both caps 0. The step only removes the keys."""
    p, _ = drafts_file(tmp_path, {"quiet_hours": "", "max_auto_replies_per_hour": 0, "group_max_per_hour": 0,
                                  "friends": [{"name": "alice", "auto_reply": True}]}, upto="discord_no_reply_limits")
    d = SettingsStore(p).s.modules.section("discord")
    assert [(f.name, f.auto_reply) for f in d.friends] == [("alice", True)] and d.persona_enabled is False


def test_the_limits_step_copes_with_odd_files_and_runs_twice():
    for raw in ({}, {"modules": None}, {"modules": {"discord": None}}):
        migrate.STEPS["discord_no_reply_limits"](raw)
    raw = {"modules": {"discord": {"quiet_hours": "x", "max_auto_replies_per_hour": 3, "group_max_per_hour": 4,
                                   "bridge_max_sends_per_hour": 9}}}
    migrate.STEPS["discord_no_reply_limits"](raw)
    once = json.loads(json.dumps(raw))
    migrate.STEPS["discord_no_reply_limits"](raw)
    assert raw == once == {"modules": {"discord": {"bridge_max_sends_per_hour": 9}}}


def test_a_fresh_install_has_none_of_the_reply_limits(tmp_path):
    d = SettingsStore(tmp_path / "settings.json").s.modules.section("discord")
    assert not any(hasattr(d, k) for k in LIMITS) and d.reply_delay_s == (2, 8) and d.bridge_max_sends_per_hour == 0
