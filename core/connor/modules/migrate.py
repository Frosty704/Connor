"""One-time, versioned settings migrations into `settings.modules.<id>`.

Older Connor versions kept optional features' settings in their own top-level sections
(`music`, `vrchat`, `discord`, `pc.discord_*`, `tools.shazam_*`, ...). Each module port adds a
*step* here that moves its keys into `modules.<id>` and decides whether the module starts out
enabled ("whatever the user had before keeps working"). Steps run on the raw JSON dict before
it is validated (connor/config.py SettingsStore._load):

* every step runs at most once: applied step ids are recorded in `modules.migrated`;
* before the first pending step changes anything, the untouched settings.json is copied to
  `settings.backup-<YYYYmmdd-HHMMSS>.json` next to it;
* a step never deletes data it doesn't understand: it moves known keys and leaves the rest
  (unknown top-level sections are dropped by validation later, but the backup keeps them);
* a fresh install (no settings.json) marks every step as done without running it.

Steps must be pure functions of the raw dict: `fn(raw: dict) -> None`. The one exception is `persona_example_links`,
which rewrites the voices' example files (backup copy first) and leaves the settings alone.
"""
from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any, Callable

log = logging.getLogger(__name__)

ALL_STEPS: list[str] = []                       # step ids, in order
STEPS: dict[str, Callable[[dict], None]] = {}


def step(step_id: str):
    def deco(fn: Callable[[dict], None]):
        if step_id not in STEPS:
            ALL_STEPS.append(step_id)
        STEPS[step_id] = fn
        return fn
    return deco


# --------------------------------------------------------------------------- helpers for steps
def section(raw: dict, name: str) -> dict:
    v = raw.get(name)
    return v if isinstance(v, dict) else {}


def module_section(raw: dict, module_id: str) -> dict:
    mods = raw.setdefault("modules", {})
    if not isinstance(mods, dict):
        mods = raw["modules"] = {}
    sec = mods.get(module_id)
    if not isinstance(sec, dict):
        sec = mods[module_id] = {}
    return sec


def set_enabled(raw: dict, module_id: str, on: bool) -> None:
    mods = raw.setdefault("modules", {})
    en = mods.get("enabled")
    if not isinstance(en, dict):
        en = mods["enabled"] = {}
    en.setdefault(module_id, bool(on))          # an explicit choice already made wins


def move(src: dict, dst: dict, keys: dict[str, str] | list[str]) -> None:
    """Move src[k] -> dst[new name] for the given keys (only those present; dst values win)."""
    pairs = keys.items() if isinstance(keys, dict) else ((k, k) for k in keys)
    for old, new in pairs:
        if old in src:
            v = src.pop(old)
            dst.setdefault(new, v)


# --------------------------------------------------------------------------- the steps
@step("vrchat")
def _vrchat(raw: dict) -> None:
    """vrchat.* -> modules.vrchat.*; the module is on iff the chatbox was on (inside the module
    the chatbox switch starts on, so turning the module on turns the chatbox on)."""
    old = section(raw, "vrchat")
    was_on = bool(old.get("chatbox_enabled", False))
    dst = module_section(raw, "vrchat")
    move(old, dst, [k for k in list(old) if k != "chatbox_enabled"])
    old.pop("chatbox_enabled", None)
    dst.setdefault("chatbox_enabled", True)
    set_enabled(raw, "vrchat", was_on)
    if not old:
        raw.pop("vrchat", None)


@step("music_foobar")
def _music_foobar(raw: dict) -> None:
    """music.* -> modules.music_foobar.*; on iff foobar control was on (the old default: on)."""
    old = section(raw, "music")
    was_on = bool(old.pop("foobar_enabled", True))
    move(old, module_section(raw, "music_foobar"), ["foobar_url", "foobar_playlist", "autostart_foobar"])
    set_enabled(raw, "music_foobar", was_on)
    if not old:
        raw.pop("music", None)


@step("song_id")
def _song_id(raw: dict) -> None:
    """tools.shazam_host / music_listen_s / music_default_source -> modules.song_id (always on before).
    The shared "Listen to" device (stt.listen_device) stays in the core."""
    move(section(raw, "tools"), module_section(raw, "song_id"),
         {"shazam_host": "shazam_host", "music_listen_s": "listen_s", "music_default_source": "default_source"})
    set_enabled(raw, "song_id", True)


@step("live_translation")
def _live_translation(raw: dict) -> None:
    """vr.subtitles / subtitle_distance_m / subtitle_size -> modules.live_translation.vr_*
    (live translation was always available: on)."""
    move(section(raw, "vr"), module_section(raw, "live_translation"),
         {"subtitles": "vr_subtitles", "subtitle_distance_m": "vr_subtitle_distance_m",
          "subtitle_size": "vr_subtitle_size"})
    set_enabled(raw, "live_translation", True)


@step("discord")
def _discord(raw: dict) -> None:
    """discord.* + pc.discord_* -> modules.discord; on if anything Discord was on (sending was
    allowed - the old default -, the persona was on, or the background client autostarted)."""
    old = section(raw, "discord")
    pc = section(raw, "pc")
    send = bool(pc.get("discord_enabled", True))
    on = send or bool(old.get("persona_enabled")) or old.get("bridge") == "background"
    dst = module_section(raw, "discord")
    move(old, dst, list(old))
    move(pc, dst, {"discord_enabled": "send_enabled", "discord_image_soft_send": "image_soft_send",
                   "discord_image_soft_send_s": "image_soft_send_s"})
    set_enabled(raw, "discord", on)
    raw.pop("discord", None)


FOOBAR_DEFAULT_URL = "http://localhost:9910/sse"


@step("music_foobar_to_mcp")
def _music_foobar_to_mcp(raw: dict) -> None:
    """The music_foobar module became the foobar2000 integration of mcp_servers:
    modules.music_foobar.* + modules.enabled.music_foobar -> one mcp_servers server entry
    {name "foobar2000", url = old foobar_url, transport "sse", enabled = the module's old on/off,
    integration "foobar2000", integration_settings {playlist, autostart}}; the mcp_servers
    module is turned on if the music module was on. Caches (album art, artist words) keep
    their paths."""
    mods = raw.get("modules")
    if not isinstance(mods, dict):
        return
    en = mods.get("enabled") if isinstance(mods.get("enabled"), dict) else {}
    if "music_foobar" not in mods and "music_foobar" not in en:
        return
    old = mods.get("music_foobar") if isinstance(mods.get("music_foobar"), dict) else {}
    was_on = bool(en.get("music_foobar", True))                 # the module's default was on
    url = str(old.get("foobar_url") or "").strip()
    if not url.lower().startswith(("http://", "https://")):
        url = FOOBAR_DEFAULT_URL
    playlist = str(old.get("foobar_playlist") or "").strip() or "Connor"
    mcp = module_section(raw, "mcp_servers")
    servers = mcp.get("servers")
    if not isinstance(servers, list):
        servers = mcp["servers"] = []
    if not any(isinstance(s, dict) and s.get("integration") == "foobar2000" for s in servers):
        taken = {str(s.get("name")) for s in servers if isinstance(s, dict)}
        name, n = "foobar2000", 2
        while name in taken:
            name, n = f"foobar2000_{n}", n + 1
        servers.append({"name": name, "url": url, "transport": "sse", "enabled": was_on, "confirm": "all",
                        "integration": "foobar2000",
                        "integration_settings": {"playlist": playlist,
                                                 "autostart": bool(old.get("autostart_foobar", True))}})
    if was_on:
        enabled = mods.get("enabled")
        if not isinstance(enabled, dict):
            enabled = mods["enabled"] = {}
        enabled["mcp_servers"] = True
    mods.pop("music_foobar", None)
    if isinstance(mods.get("enabled"), dict):
        mods["enabled"].pop("music_foobar", None)


@step("whisper_compute_int8")
def _whisper_compute_int8(raw: dict) -> None:
    """The Whisper default went from float16 to int8_float16 (half the GPU memory, same speed).
    Every save writes all fields, so a file holding the old default gets the new one. Runs once,
    so choosing float16 again afterwards sticks; any other value stays as it is."""
    stt = section(raw, "stt")
    if stt.get("whisper_compute_type") == "float16":
        stt["whisper_compute_type"] = "int8_float16"


@step("translate_engine_ids")
def _translate_engine_ids(raw: dict) -> None:
    """There are two local translators now, so the engine setting names the model. `local` becomes
    `gemma`: Gemma 4 is what it meant until the one commit that made it TranslateGemma, and it's the
    local default again. Every save writes all fields, so most files hold it without anyone choosing
    it. Azure and Whisper + Claude stay as they are."""
    mods = section(raw, "modules")
    for module_id, key in (("live_translation", "engine"), ("vrchat", "translate_engine")):
        sec = section(mods, module_id)
        if sec.get(key) == "local":
            sec[key] = "gemma"


@step("remove_dead_keys")
def _remove_dead_keys(raw: dict) -> None:
    """Two settings left the models. tools.music_device (the old music-only picker) moves to
    stt.listen_device unless that's already set, so a file that never loaded since keeps its
    device. modules.discord.bridge_send_cap_v was a marker for a step that keeps working on the
    raw `discord` section; the `discord` step above brought it along. Changes nothing the second
    time."""
    tools = section(raw, "tools")
    old = str(tools.pop("music_device", "") or "").strip()
    if old:
        stt = raw.get("stt")
        if not isinstance(stt, dict):
            stt = raw["stt"] = {}
        if not str(stt.get("listen_device") or "").strip():
            stt["listen_device"] = old
    section(section(raw, "modules"), "discord").pop("bridge_send_cap_v", None)


@step("confirm_groups")
def _confirm_groups(raw: dict) -> None:
    """How a confirmation asks became one core setting per group (settings.confirm, see
    connor/confirm_policy.py). The Discord image soft send moves there with its values:
    modules.discord.image_soft_send (on by default) -> confirm.discord_images.mode "soft" / "ask",
    image_soft_send_s (5 by default) -> confirm.discord_images.soft_s. A value already in
    confirm.discord_images wins. Every other group starts at "ask", as before."""
    disc = section(section(raw, "modules"), "discord")
    soft = disc.pop("image_soft_send", True)
    secs = disc.pop("image_soft_send_s", 5.0)
    conf = raw.get("confirm")
    if not isinstance(conf, dict):
        conf = raw["confirm"] = {}
    grp = conf.get("discord_images")
    if not isinstance(grp, dict):
        grp = conf["discord_images"] = {}
    on = soft.strip().lower() in ("true", "1", "yes", "on") if isinstance(soft, str) else bool(soft)
    grp.setdefault("mode", "soft" if on else "ask")
    grp.setdefault("soft_s", secs if isinstance(secs, (int, float)) and not isinstance(secs, bool) else 5.0)


@step("module_defaults_for_new_installs")
def _module_defaults_for_new_installs(raw: dict) -> None:
    """Song ID and Live translation now start off on a new install (the first needs a paid Shazam key, the
    second an Azure key). A fresh install skips every step, so it gets the new defaults. An install that already
    exists was running with them on by default and has no entry in modules.enabled: write the old default down,
    so it keeps working. An explicit choice already made wins."""
    set_enabled(raw, "song_id", True)
    set_enabled(raw, "live_translation", True)


_OLD_CONFIRM_MODE = {"pc_commands": "ask", "close_apps": "ask", "discord_messages": "ask", "discord_images": "soft",
                     "discord_drafts": "ask", "discord_start": "ask", "mcp_tools": "ask", "coding_agent": "ask",
                     "hermes": "ask", "music_playlists": "ask"}
_OLD_CONFIRM_GROUPS = tuple(_OLD_CONFIRM_MODE)
_STRICTNESS = {"never": 0, "soft": 1, "ask": 2}
# the module waits that became the shared Ask wait: (module id, key, old default)
_OLD_ASK_WAITS = (("hermes", "permission_timeout_s", 120.0), ("coding_agent", "permission_timeout_s", 120.0),
                  ("discord", "draft_confirm_timeout_s", 45.0))


def _num(v: Any) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v == v else None


def _saved_mode(conf: dict, key: str) -> str:
    """The mode a group had: a saved one (an unknown value was read as Ask, as the model did), or the
    old default when nothing was saved."""
    g = conf.get(key)
    if not isinstance(g, dict) or "mode" not in g:
        return _OLD_CONFIRM_MODE[key]
    return g["mode"] if g["mode"] in _STRICTNESS else "ask"


def _stricter(*modes: str) -> str:
    return max(modes, key=lambda m: _STRICTNESS[m])


@step("confirmations_one_place")
def _confirmations_one_place(raw: dict) -> None:
    """Confirmations in one place (General tab: two rows, one Go ahead wait, one Ask wait).

    * confirm.pc_commands <- the stricter of pc_commands and close_apps (ask > soft > never);
      confirm.discord_sends <- the stricter of discord_messages and discord_images. The old
      discord_start group isn't counted: starting the background client is part of a send, and a
      default Ask there would otherwise undo a deliberate Go ahead on the sends. pc.allow_shell and
      modules.discord.send_enabled stay as they are: they are the rows' Off.
    * confirm.soft_s <- the longest saved go-ahead seconds among the rows that ended up on Go ahead
      (a longer wait is the stricter one), else the new default.
    * confirm.mcp_tools and confirm.music_playlists go. Each MCP server keeps the Confirm it saved;
      a server that saved none gets the old default written down ("all"), because the default of
      a new server is Don't ask now.
    * confirm.coding_agent and confirm.hermes go. The module's Permissions select is the only
      control for the agent's requests and keeps what it saved; one that saved nothing gets the old
      default "ask" written down, because the default of a new install is Allow all now. What those
      two groups also decided (starting a coding task, Hermes asking Connor to change something)
      follows the saved Permissions select now (Allow all = no question), and that select is
      written down as "ask" when nothing was saved, so an old install that never chose keeps being
      asked. Deleting a coding task's session always asks.
    * permission_timeout_s of Hermes and the coding agent and draft_confirm_timeout_s of Discord
      are the Ask wait now: one that was changed from its default and is longer than the Ask wait
      lifts it (an answer isn't cut off sooner than before).
    * Every group's own soft_s goes with the old groups.
    Nothing is lost silently: the untouched file is copied before any step runs."""
    mods = raw.setdefault("modules", {})
    if not isinstance(mods, dict):
        mods = raw["modules"] = {}
    conf = raw.get("confirm")
    if not isinstance(conf, dict):
        conf = raw["confirm"] = {}

    # --- the two rows (read every old group first: they are removed below)
    old = {key: _saved_mode(conf, key) for key in _OLD_CONFIRM_GROUPS}
    saved_secs = {key: _num(conf[key].get("soft_s")) for key in _OLD_CONFIRM_GROUPS if isinstance(conf.get(key), dict)}
    new = {"pc_commands": _stricter(old["pc_commands"], old["close_apps"]),
           "discord_sends": _stricter(old["discord_messages"], old["discord_images"]),
           "discord_drafts": old["discord_drafts"]}
    row_of = {"pc_commands": "pc_commands", "close_apps": "pc_commands", "discord_messages": "discord_sends",
              "discord_images": "discord_sends", "discord_drafts": "discord_drafts"}
    secs = []
    for key, row in row_of.items():
        if old[key] == "soft" and new[row] == "soft":
            n = saved_secs.get(key)
            secs.append(n if n is not None else 5.0 if key == "discord_images" else 10.0)   # the old defaults
    ask = _num(conf.get("ask_timeout_s"))
    ask = 90.0 if ask is None else ask
    waits_lifted = False
    for mid, key, default in _OLD_ASK_WAITS:
        sec = section(mods, mid)
        n = _num(sec.pop(key, None))
        if n is not None and n != default and n > ask:
            ask, waits_lifted = n, True
    for group in _OLD_CONFIRM_GROUPS:
        conf.pop(group, None)
    for row, mode in new.items():
        conf[row] = {"mode": mode}
    conf["soft_s"] = max(secs) if secs else 5.0
    if waits_lifted:
        conf["ask_timeout_s"] = ask

    # --- Hermes and the coding agent: the Permissions select is the one control
    for mid in ("hermes", "coding_agent"):
        sec = module_section(raw, mid)
        pol = sec.get("permission_policy")
        sec["permission_policy"] = pol if pol in ("ask", "allow_reads", "allow_all") else "ask"   # the old default, kept

    # --- MCP servers: each one's Confirm; one that saved none keeps the old default "all"
    servers = section(mods, "mcp_servers").get("servers")
    for s in servers if isinstance(servers, list) else []:
        if isinstance(s, dict) and "confirm" not in s:
            s["confirm"] = "all"


@step("discord_drafts_removed")
def _discord_drafts_removed(raw: dict) -> None:
    """A friend with auto-reply off is listed but not answered, so the three settings about their
    drafts are gone (draft_when_not_auto, speak_drafts, auto_min_confidence) and so is the
    Confirmations group of those drafts (confirm.discord_drafts). The saved values are dropped, not
    carried over: the owner's copy had drafts off, so nothing changes there. The safety hold asks
    through a kind that is in no group. Changes nothing the second time."""
    disc = section(section(raw, "modules"), "discord")
    for key in ("draft_when_not_auto", "speak_drafts", "auto_min_confidence"):
        disc.pop(key, None)
    conf = raw.get("confirm")
    if isinstance(conf, dict):
        conf.pop("discord_drafts", None)


@step("discord_friend_notice")
def _discord_friend_notice(raw: dict) -> None:
    """Discord tab shows a one-time notice the first time a friend is added on an install where the
    persona was never on (settings.modules.discord.friend_notice_seen). An install that already has
    friends or has the persona on has been through that, so it starts as seen. A fresh install skips
    every step and gets the default (not seen)."""
    disc = section(section(raw, "modules"), "discord")
    if "friend_notice_seen" in disc:
        return
    if disc.get("persona_enabled") is True or disc.get("friends"):
        disc["friend_notice_seen"] = True


@step("discord_no_reply_limits")
def _discord_no_reply_limits(raw: dict) -> None:
    """The persona has no quiet hours and no hourly cap on replies any more, so the three settings are
    gone (quiet_hours, max_auto_replies_per_hour, group_max_per_hour). The saved values are dropped, not
    carried over: the owner's copy had none of them set (quiet hours empty, both caps 0 = unlimited), so
    nothing changes there. An install that did set one loses that limit, which the untouched backup
    still has. bridge_max_sends_per_hour stays: it is the account's own cap. Changes nothing the
    second time."""
    disc = section(section(raw, "modules"), "discord")
    for key in ("quiet_hours", "max_auto_replies_per_hour", "group_max_per_hour"):
        disc.pop(key, None)


# --------------------------------------------------------------------------- UX chunk 3c
# Settings that nobody changed became fixed values, and pairs that said one thing became one control.
# Every step below drops the old keys (the untouched file is copied before the first step runs), keeps a
# merged choice by the rule "the saved value that changes behaviour from the default wins", and says in
# the log when a dropped value differed from the fixed one, because that install's behaviour changes.
def _flag(v: Any, default: bool) -> bool:
    """A saved boolean as the model read it (an unknown value counts as the default)."""
    if isinstance(v, bool):
        return v
    if isinstance(v, str) and v.strip().lower() in ("true", "1", "yes", "on", "false", "0", "no", "off"):
        return v.strip().lower() in ("true", "1", "yes", "on")
    return default


def _fixed(sec: dict, key: str, value: Any, what: str) -> None:
    """Drop a saved setting that is a fixed value now; log it when it was something else."""
    if key not in sec:
        return
    old = sec.pop(key)
    if old != value:
        log.info("settings: %s was %r; it is fixed at %r now", what, old, value)


@step("ux3c_llm_general")
def _ux3c_llm_general(raw: dict) -> None:
    """Language model, General and PC control.

    * llm.route_vision_to_smart + llm.route_pc_tasks_to_smart -> llm.route_to_smart: PC tasks on ->
      captures_and_pc (which also routes captures), else captures on -> captures, else never. A file that
      had only PC tasks on gains capture routing: the choice has no "PC tasks only" value.
    * llm.web_search + llm.web_fetch -> llm.web: on only when both were on. A switch the user turned
      off is the one that changes behaviour, and a search that was off (it costs money) stays off.
    * Fixed: llm.max_tokens 8192 (raised to 16000 at xhigh and max effort, as before), llm.tool_search
      on, general.timezone empty (this PC's zone), pc.steam_library_scan on."""
    llm = section(raw, "llm")
    if "route_vision_to_smart" in llm or "route_pc_tasks_to_smart" in llm:
        vision = _flag(llm.pop("route_vision_to_smart", None), True)
        pc = _flag(llm.pop("route_pc_tasks_to_smart", None), False)
        llm["route_to_smart"] = "captures_and_pc" if pc else "captures" if vision else "never"
    if "web_search" in llm or "web_fetch" in llm:
        search = _flag(llm.pop("web_search", None), True)        # both popped: `and` would skip the second pop
        fetch = _flag(llm.pop("web_fetch", None), True)
        llm["web"] = search and fetch
    _fixed(llm, "max_tokens", 8192, "llm.max_tokens")
    _fixed(llm, "tool_search", True, "llm.tool_search")
    _fixed(section(raw, "general"), "timezone", "", "general.timezone")
    _fixed(section(raw, "pc"), "steam_library_scan", True, "pc.steam_library_scan")


@step("ux3c_speech")
def _ux3c_speech(raw: dict) -> None:
    """Speech recognition and output.

    * stt.webspeech_lang -> stt.azure_language (one locale for both cloud engines): the one that is not
      the default wins; when both are set and differ, the one the saved engine reads (the browser's
      for webspeech, Azure's otherwise).
    * tts.elevenlabs_short_only + tts.elevenlabs_short_max_chars -> tts.elevenlabs_max_chars (0 = every
      reply): the number while the saver was on, else 0.
    * Fixed: Whisper's compute type (int8_float16 on the GPU, int8 on the CPU: the CPU can't load the
      other), Parakeet threads 4, live text interval 1000 ms, max utterance 60 s, ignore blips under
      250 ms, continuous auto-off 8 s, wait after a bare wake word 6 s, tts.fallback_to_azure on."""
    stt = section(raw, "stt")
    if "webspeech_lang" in stt:
        web = str(stt.pop("webspeech_lang") or "").strip()
        azure = str(stt.get("azure_language") or "").strip() or "en-US"
        if web and web != azure:
            if azure == "en-US" or stt.get("engine") == "webspeech":
                stt["azure_language"] = web
                log.info("settings: stt.webspeech_lang was %r; the Azure language (stt.azure_language) was %r and is %r now", web, azure, web)
            else:
                log.info("settings: stt.webspeech_lang was %r; the browser engine uses the Azure language %r now", web, azure)
    if "whisper_compute_type" in stt:             # chosen by device now: no one value to name
        old = stt.pop("whisper_compute_type")
        if old not in ("int8_float16", "int8"):
            log.info("settings: stt.whisper_compute_type was %r; it is chosen by device now (int8_float16 on the GPU, int8 on the CPU)", old)
    for key, value in (("parakeet_threads", 4), ("parakeet_gpu_preview_ms", 1000),
                       ("max_utterance_s", 60), ("min_speech_ms", 250), ("continuous_idle_off_s", 0),
                       ("wake_follow_s", 6)):
        _fixed(stt, key, value, f"stt.{key}")
    tts = section(raw, "tts")
    if "elevenlabs_short_only" in tts or "elevenlabs_short_max_chars" in tts:
        saver = _flag(tts.pop("elevenlabs_short_only", None), False)
        chars = tts.pop("elevenlabs_short_max_chars", 300)
        chars = int(chars) if isinstance(chars, (int, float)) and not isinstance(chars, bool) and chars == chars else 300
        tts["elevenlabs_max_chars"] = max(0, chars) if saver else 0
    _fixed(tts, "fallback_to_azure", True, "tts.fallback_to_azure")


@step("ux3c_vr_overlay")
def _ux3c_vr_overlay(raw: dict) -> None:
    """VR and the overlay.

    * overlay.seconds + vr.popup_seconds -> vr.popup_seconds, the one card time (headset and desktop):
      the one that is not the default 8 wins; both set and different, the headset's.
    * overlay.transcription, transcription_vr, reply and reply_vr -> overlay.caption: nothing wanted
      anywhere -> off; the caption in at least one place -> said_reply when the reply was on in every
      place the caption was on, else said. A reply wanted with no caption anywhere goes (the choice
      has no reply-only value).
    * Fixed: vr.capture_pending_s 120, vr.frame_aspect hands, overlay.desktop_when_headset_off on.
    The six wrist offsets stay: grabbing the panel in VR writes them, and the VR tab resets them."""
    vr, ov = section(raw, "vr"), section(raw, "overlay")
    if "seconds" in ov:
        seconds = ov.pop("seconds")
        mine = vr.get("popup_seconds")
        num = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool) and v == v   # noqa: E731
        if num(seconds) and (not num(mine) or mine == 8) and seconds != 8:
            vr["popup_seconds"] = float(seconds)
        elif num(seconds) and num(mine) and mine != 8 and seconds != 8 and seconds != mine:
            log.info("settings: overlay.seconds was %r; the card time is vr.popup_seconds %r now", seconds, mine)
    if any(k in ov for k in ("transcription", "transcription_vr", "reply", "reply_vr")):
        cap = [(_flag(ov.pop("transcription", None), True), _flag(ov.pop("reply", None), True)),            # desktop
               (_flag(ov.pop("transcription_vr", None), True), _flag(ov.pop("reply_vr", None), True))]       # headset
        shown = [reply for said, reply in cap if said]
        ov["caption"] = "off" if not shown else "said_reply" if all(shown) else "said"
        if not all(a and b for a, b in cap):
            log.info("settings: the caption on/off switches were %r; overlay.caption is %r now", cap, ov["caption"])
    _fixed(vr, "capture_pending_s", 120, "vr.capture_pending_s")
    _fixed(vr, "frame_aspect", "hands", "vr.frame_aspect")
    _fixed(ov, "desktop_when_headset_off", True, "overlay.desktop_when_headset_off")


@step("ux3c_vrchat")
def _ux3c_vrchat(raw: dict) -> None:
    """The VRChat module.

    * speech_pause_ms -> stt.endpoint_silence_ms (one Silence to end): the one that is not the default
      700 wins; both set and different, the Voice tab's.
    * speech_sounds: dropped; the chatbox cues follow the Sounds switch (general.sound_effects) now.
      That switch is left as it is: carrying the mute over would silence Connor's listening, done,
      error and thinking sounds for an install that only muted the chatbox cue. Logged when it was off.
    * translate_from -> speech_language, only while translating (it had no effect otherwise).
    * Fixed: min_interval_s 1.6 and max_chars 144 (VRChat's limits), notify_sound off, translation_tag
      on, speech_idle_off_s 120."""
    mod = section(section(raw, "modules"), "vrchat")
    if "speech_pause_ms" in mod:
        pause = mod.pop("speech_pause_ms")
        stt = raw.get("stt") if isinstance(raw.get("stt"), dict) else {}
        mine = stt.get("endpoint_silence_ms")
        num = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool) and v == v   # noqa: E731
        if num(pause) and pause != 700:
            if not num(mine) or mine == 700:
                raw["stt"] = stt
                stt["endpoint_silence_ms"] = int(pause)
            elif pause != mine:
                log.info("settings: vrchat speech_pause_ms was %r; Silence to end is stt.endpoint_silence_ms %r now", pause, mine)
    if "speech_sounds" in mod:
        if not _flag(mod.pop("speech_sounds"), True):
            log.info("settings: the chatbox sounds were off; they follow the Sounds switch (general.sound_effects) now")
    if "translate_from" in mod:
        frm = str(mod.pop("translate_from") or "").strip()
        if frm and _flag(mod.get("translate_enabled"), False):
            mod["speech_language"] = frm
        elif frm:
            log.info("settings: vrchat translate_from was %r while translating was off; speech_language stays", frm)
    for key, value in (("min_interval_s", 1.6), ("max_chars", 144), ("notify_sound", False), ("translation_tag", True),
                       ("speech_idle_off_s", 120)):
        _fixed(mod, key, value, f"modules.vrchat.{key}")


@step("ux3c_agents")
def _ux3c_agents(raw: dict) -> None:
    """Hermes, the coding agent and Song ID: settings nobody changed are fixed.

    Hermes: new session every day, keeps the connection 30 minutes, 4000 characters of a result, always
    carries on when a late result arrives, notices may be read aloud. Coding agent: keeps a finished
    task's agent 30 minutes, doesn't speak plan steps. Song ID: sends 5 seconds, listens to the PC's
    audio while Listen to is Automatic."""
    mods = section(raw, "modules")
    for mid, items in (("hermes", (("new_session_every", "day"), ("continue_when_done", True), ("idle_close_minutes", 30),
                                   ("max_result_chars", 4000), ("spoken_notices", True))),
                       ("coding_agent", (("idle_close_minutes", 30), ("speak_progress", False))),
                       ("song_id", (("listen_s", 5), ("default_source", "system")))):
        sec = section(mods, mid)
        for key, value in items:
            _fixed(sec, key, value, f"modules.{mid}.{key}")


@step("voices_detail")
def _voices_detail(raw: dict) -> None:
    """Voices tab (UX chunk 3b-2): how much of a voice is sent to a friend's or group's conversation is the voice's
    own setting now, not each friend's and group's Detail. `persona.voice_send` maps a profile id to "card" or
    "full"; no entry is "default" (the usual rule for that conversation).

    * A row (friend or group) that chose card or full votes for the voice it uses (its `profile`, or the Discord
      surface's when that is blank). Rows on Default don't vote. Where every voting row agrees, that is the
      voice's setting. Where they disagree it is "full" (some row asked for the whole text), and the log says
      so. A voice that rows on Default also use is logged too, because those rows follow it now.
    * The surfaces (Connor's, Discord's) take no part: their own Send, examples, style lines, strength and note
      are left exactly as saved, and `voice_send` is never read for them (connor/personas/voice.py resolve). Only
      the rows that used to have a Detail read it.
    * name_mode: a character on Connor says its own name and Discord keeps the owner's, with no control for
      either now. A saved value that differs is set to that, and logged.
    Every row's `detail` is dropped. The untouched file is copied before any step runs."""
    mods = section(raw, "modules")
    disc = section(mods, "discord")
    persona = section(raw, "persona")
    surfaces = {"connor": section(persona, "connor"), "discord": section(disc, "surface")}
    surface_profile = str(surfaces["discord"].get("profile") or "me")
    votes: dict[str, dict[str, list[str]]] = {}                  # voice -> {"card": [who], "full": [who], "default": [who]}

    for kind in ("friends", "groups"):
        rows = disc.get(kind)
        for i, row in enumerate(rows if isinstance(rows, list) else []):
            if not isinstance(row, dict):
                continue
            choice = row.pop("detail", "default")
            choice = choice if choice in ("card", "full") else "default"
            pid = str(row.get("profile") or surface_profile)
            votes.setdefault(pid, {"card": [], "full": [], "default": []})[choice].append(f"{kind[:-1]} {i + 1}")

    picked: dict[str, str] = {}
    for pid, v in votes.items():
        if pid == "connor" and (v["card"] or v["full"]):
            log.info("settings: voice 'connor' (Connor's own) has no short version and no example lines, so the Send of %s "
                     "changes nothing", ", ".join(v["card"] + v["full"]))
        if pid == "connor" or not (v["card"] or v["full"]):
            continue
        picked[pid] = "full" if v["full"] else "card"
        if v["card"] and v["full"]:
            log.info("settings: voice %r was set to card by %s and to full by %s; it is full now", pid,
                     ", ".join(v["card"]), ", ".join(v["full"]))
        if v["default"]:
            log.info("settings: voice %r is %s now; %s were on Default and follow it", pid, picked[pid], ", ".join(v["default"]))
    if picked:
        sends = persona.get("voice_send")
        sends = persona["voice_send"] = sends if isinstance(sends, dict) else {}
        for pid, choice in picked.items():
            sends.setdefault(pid, choice)
        raw["persona"] = persona

    for place, name_mode, label in (("connor", "adopt", "Connor"), ("discord", "keep", "Discord")):
        surf = surfaces[place]
        if "name_mode" in surf and surf["name_mode"] != name_mode:
            log.info("settings: the %s surface's name_mode was %r; it is fixed at %r now (a character says its own name on "
                     "Connor, and Discord keeps yours)", label, surf["name_mode"], name_mode)
            surf["name_mode"] = name_mode


def rewrite_example_links(root: Path | None = None) -> list[dict]:
    """Every voice's saved example lines (<root>/<id>/examples.jsonl, root = data/persona/profiles) with URLs replaced
    by [image], [video], [gif] or [link] (connor/personas/links.py), and rows that were only a link or a picture left
    out. A file that changes is first copied to examples.backup-<time>.jsonl beside it; one that doesn't is not touched
    (so a second run does nothing, and makes no backup). Nothing else in a voice's folder is read or written, and
    the line endings stay as they were. -> one summary per file that was read:
    {file, rows, url_lines, tag_only_dropped, duplicates_dropped, rows_after, rewritten, backup}."""
    from ..personas import links, store as pstore
    root = Path(root) if root is not None else pstore.profiles_dir()
    out: list[dict] = []
    failed: list[str] = []
    for path in sorted(root.glob("*/examples.jsonl")) if root.is_dir() else []:
        try:
            out.append(_rewrite_examples_file(path, links))
        except Exception:
            log.exception("could not clean the links in %s", path)
            failed.append(path.parent.name)
    if failed:
        raise RuntimeError("example lines not cleaned for: " + ", ".join(failed))
    return out


def _rewrite_examples_file(path: Path, links) -> dict:
    data = path.read_bytes()
    eol = "\r\n" if b"\r\n" in data else "\n"
    res = {"file": str(path), "rows": 0, "url_lines": 0, "tag_only_dropped": 0, "duplicates_dropped": 0,
           "rows_after": 0, "rewritten": False, "backup": ""}
    kept: list[str] = []
    seen: set[str] = set()                          # lines kept so far
    made: set[str] = set()                          # lines this cleaning rewrote: a later copy of one is a duplicate
    changed = False
    for raw in data.decode("utf-8").split("\n"):
        line = raw[:-1] if raw.endswith("\r") else raw
        if not line.strip():
            continue
        try:
            d = json.loads(line)
        except ValueError:
            kept.append(line)                       # not a row of ours: left exactly as it was
            continue
        if not isinstance(d, dict) or not str(d.get("line") or "").strip():
            kept.append(line)
            continue
        res["rows"] += 1
        old, ctx = str(d["line"]), str(d.get("context") or "")
        had_url = links.has_url(old) or links.has_url(ctx)
        res["url_lines"] += links.has_url(old)
        new = links.clean_line(old)
        if new is None:
            res["tag_only_dropped"] += 1            # only a link or a picture: not an example
            changed = True
            continue
        key = " ".join(new.split()).casefold()
        if key in made:
            res["duplicates_dropped"] += 1          # the same as a line this cleaning made: a voice keeps a line once
            changed = True
            continue
        if had_url or new != old:
            if key in seen:
                res["duplicates_dropped"] += 1
                changed = True
                continue
            d["line"] = " ".join(new.split())
            if "context" in d:
                d["context"] = " ".join(links.scrub(ctx).split())
            line = json.dumps(d, ensure_ascii=False)
            made.add(key)
            changed = True
        seen.add(key)
        kept.append(line)
    res["rows_after"] = sum(1 for k in kept if _is_row(k))
    if changed:
        stamp = time.strftime("%Y%m%d-%H%M%S")
        backup = path.with_name(f"{path.stem}.backup-{stamp}{path.suffix}")
        n = 1
        while backup.exists():
            n += 1
            backup = path.with_name(f"{path.stem}.backup-{stamp}-{n}{path.suffix}")
        backup.write_bytes(data)                    # if this fails the file is left as it is
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_bytes((eol.join(kept) + eol).encode("utf-8"))
        tmp.replace(path)
        res.update(rewritten=True, backup=str(backup))
        log.info("example lines of %s cleaned of links: %d rows, %d had a link, %d only a link or picture dropped, "
                 "%d duplicates dropped, %d left (backup: %s)", path.parent.name, res["rows"], res["url_lines"],
                 res["tag_only_dropped"], res["duplicates_dropped"], res["rows_after"], backup.name)
    return res


def _is_row(line: str) -> bool:
    try:
        d = json.loads(line)
    except ValueError:
        return False
    return isinstance(d, dict) and bool(str(d.get("line") or "").strip())


@step("persona_example_links")
def _persona_example_links(raw: dict) -> None:
    """Links and media URLs never reach a voice's examples (connor/personas/links.py): the voices' saved example files
    are rewritten once, after a backup copy beside each. The settings are not touched. Reading cleans what is saved too,
    so this only makes the files themselves right."""
    rewrite_example_links()


# --------------------------------------------------------------------------- runner
def _backup(path: Path) -> Path | None:
    try:
        if not path.exists():
            return None
        stamp = time.strftime("%Y%m%d-%H%M%S")
        out = path.with_name(f"{path.stem}.backup-{stamp}.json")
        n = 1
        while out.exists():
            n += 1
            out = path.with_name(f"{path.stem}.backup-{stamp}-{n}.json")
        out.write_bytes(path.read_bytes())
        return out
    except Exception:
        log.exception("could not back up %s before migrating it", path)
        raise


def pending(raw: dict) -> list[str]:
    mods = raw.get("modules") if isinstance(raw, dict) else None
    done = set((mods or {}).get("migrated") or []) if isinstance(mods, dict) else set()
    return [s for s in ALL_STEPS if s not in done]


def migrate_raw(raw: Any, path: Path) -> bool:
    """Apply pending steps in place (backup first). -> True if anything was applied."""
    if not isinstance(raw, dict):
        return False
    todo = pending(raw)
    if not todo:
        return False
    backup = _backup(Path(path))
    mods = raw.setdefault("modules", {})
    if not isinstance(mods, dict):
        mods = raw["modules"] = {}
    done = list(mods.get("migrated") or [])
    for sid in todo:
        try:
            STEPS[sid](raw)
        except Exception:
            log.exception("settings migration step %s failed (settings left as they were for it)", sid)
            continue
        done.append(sid)
    raw["modules"]["migrated"] = done
    log.info("settings migrated to modules: %s%s", ", ".join(todo),
             f" (backup: {backup.name})" if backup else "")
    return True


def dumps(raw: dict) -> str:        # debugging helper
    return json.dumps(raw, indent=2, ensure_ascii=False)
