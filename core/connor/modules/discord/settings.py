"""settings.modules.discord - everything Discord: sending, the background client (bridge), the persona."""
from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from ...config import PersonaSurface, advanced
from ...providers import legacy_provider

MAX_PREFIX = 40
_CHANNEL_LINK = re.compile(r"/channels/@me/(\d{15,22})")


def clean_prefix(prefix: str | None) -> str:
    """A per-DM prefix as stored: one line, no leading '/' (that would make every message a
    slash command), and short enough to leave the message room."""
    p = " ".join(str(prefix or "").split()).lstrip("/ ")
    return p[:MAX_PREFIX].rstrip()


def channel_id_of(text: str | None) -> str:
    """The channel ID in a Discord DM link, or a bare ID. "" for anything else."""
    s = str(text or "").strip()
    m = _CHANNEL_LINK.search(s)
    if m:
        return m.group(1)
    return s if s.isdigit() and 15 <= len(s) <= 22 else ""


class DiscordFriend(BaseModel):
    name: str                              # display name / username as shown in Discord
    user_id: str = ""                      # Discord user id (from the data package), optional
    auto_reply: bool = False               # answer this friend (off: listed, but not answered)
    notes: str = ""                        # relationship context for the persona
    aliases: list[str] = Field(default_factory=list)   # other names they show up as (display name vs username)
    prefix: str = ""                       # put at the start of every text Connor sends this DM; "" = none
    # persona profile for this DM; "" = the Discord surface's. How much of it is sent is the voice's
    # own setting (settings.persona.voice_send); it was a `detail` here, which the migration step
    # "voices_detail" moved there.
    profile: str = ""

    @field_validator("prefix")
    @classmethod
    def _one_line(cls, v: str) -> str:
        return clean_prefix(v)


class DiscordGroup(BaseModel):
    """A group DM the bridge watches. Keyed by channel ID, because a group's name can change and
    an unnamed group is only its members' names."""
    id: str                                # channel ID, from the link of its entry in the DM list
    name: str = ""                         # the name when it was added; the DM list's name wins
    mode: Literal["off", "addressed", "everything"] = "off"    # how the persona behaves here
    prefix: str = ""                       # put at the start of every text Connor sends this group
    profile: str = ""                      # persona profile for this group; "" = the Discord surface's
    notes: str = ""                        # the group's own notes for the persona

    @field_validator("prefix")
    @classmethod
    def _one_line(cls, v: str) -> str:
        return clean_prefix(v)

    @field_validator("id")
    @classmethod
    def _channel(cls, v: str) -> str:
        return channel_id_of(v)


class DiscordSettings(BaseModel):
    # sending (agent tools): the "Off" of the General tab's Discord sends row, which writes it
    send_enabled: bool = True              # discord_send_message / discord_send_image
    # How a send asks (Ask, Go ahead unless I say no, or Don't ask) is a core Confirmations
    # setting: settings.confirm.discord_sends (messages, images, starting the background client).
    # A reply held for its safety always asks and is in no group. The old image_soft_send /
    # image_soft_send_s moved to confirm (migration steps "confirm_groups", then
    # "confirmations_one_place").

    persona_enabled: bool = False
    # "background" = run the hidden background client - the only way Connor
    # sends/reads Discord; "off" = don't autostart it (a send asks to start it for the session).
    # "desktop" is a legacy value (the main-client automation was removed) and acts like "off".
    bridge: Literal["desktop", "background", "off"] = "off"
    # which Discord the background client is: one the owner doesn't use themselves (Discord tab)
    bridge_build: Literal["stable", "ptb", "canary"] = "stable"
    friends: list[DiscordFriend] = Field(default_factory=list)
    groups: list[DiscordGroup] = Field(default_factory=list)    # watched group DMs, each with its persona mode
    self_aliases: list[str] = Field(default_factory=list)       # other names people call you in a group
    # "everything": the chat has to be quiet this long, but it never waits longer than the second
    group_quiet_s: float = advanced(45.0, group="Discord", title="Group quiet gap", ge=5.0, le=1800.0,
                                    description="Seconds a group chat stays quiet before Auto to everything replies.")
    group_max_wait_s: float = advanced(180.0, group="Discord", title="Group longest wait", ge=10.0, le=7200.0,
                                       description="Seconds it waits if the group chat never settles.")
    group_min_gap_s: float = Field(180.0, ge=0.0, le=7200.0)    # at least this long between replies in a group
    # A friend with auto_reply off is listed but not answered: no model call, no draft. The Discord
    # tab adds a new friend with auto_reply on. The first time one is added on an install where
    # the persona was never on, the tab shows a notice (terms, cost) and sets this, so it shows once.
    # There are no quiet hours and no hourly cap on replies (they were settings quiet_hours,
    # max_auto_replies_per_hour and group_max_per_hour; the migration step "discord_no_reply_limits"
    # drops them). What stops a reply is Pause, the master switch and the friend's own switch; what
    # caps the account's sends is bridge_max_sends_per_hour below.
    friend_notice_seen: bool = False
    # The reply tuning is in the Advanced tab (Discord persona), next to Persona safety.
    reply_delay_s: tuple[int, int] = advanced(
        (2, 8), group="Discord persona", title="Reply delay",
        description="Seconds to wait before an auto-reply goes out, a random time between the two numbers.")
    # reply generation cost/speed: short chat replies don't need deep reasoning
    persona_effort: Literal["default", "low", "medium", "high"] = advanced(
        "low", group="Discord persona", title="Reply effort",
        description="How hard the reply model thinks. Low is fast and cheap, and short chat replies don't need more.",
        labels={"default": "Model default", "low": "Low (fast, cheap - recommended)", "medium": "Medium", "high": "High"})
    persona_thinking: bool = advanced(
        False, group="Discord persona", title="Think first",
        description="Think before replying (slower, pricier)")
    # How much work Build from messages puts in on You (quick | normal | thorough; docs/discord-persona.md). Another voice
    # keeps its own in its profile.json (build_effort). Chosen next to Build in the Voices tab, so it has no row elsewhere.
    persona_build_effort: Literal["quick", "normal", "thorough"] = Field("normal", json_schema_extra={"hidden": True})
    burst_wait_s: float = advanced(
        2.5, group="Discord persona", title="Burst wait", ui_min=0.0, ui_max=30.0,
        description="Seconds to wait for a friend's follow-up messages, so one reply covers them all.")
    # background bridge (the chosen build on a hidden desktop, driven via UI Automation)
    bridge_poll_s: float = 2.5             # UIA poll of the hidden client (~50 ms each)
    bridge_watch_all: bool = False         # False = only friends in the list above
    bridge_typing_cps: float = 14.0        # typing speed (chars/s) - friends see "typing…"
    bridge_park_after_s: float = 120       # go back to the Friends view after idle
    bridge_keep_running: bool = False      # keep the client running when Connor exits
    bridge_extra_flags: list[str] = Field(default_factory=list)
    # hard cap on everything the background client sends in an hour; 0 = unlimited. It is the one hourly
    # limit left, a brake on the account, and it is in Advanced by the owner's choice (the guard-rail test
    # names it as the one per-hour setting there).
    bridge_max_sends_per_hour: int = advanced(
        0, group="Discord persona", title="Sends per hour", ui_min=0, ui_max=1000,
        description="The most messages the background client sends in an hour, all chats together. 0 is no limit.")
    # persona engine
    self_user_id: str = ""                 # your Discord user id (auto-learned from your data package)
    self_names: list[str] = Field(default_factory=list)   # your display name(s) in imported logs
    # the reply model is a provider and a model: persona_model is the one row in the Advanced tab, drawn as the
    # model picker, which writes persona_provider with it ("provider_key" says which setting that is)
    persona_provider: str = Field("", json_schema_extra={"hidden": True})   # the reply model's provider (connor/providers.py), filled in below
    persona_model: str = Field(                                             # reply model; "" = llm.fast_model (profile build uses llm.smart_model)
        "", title="Reply model",
        description="Which model writes the replies. Empty follows the Fast model. Each reply is one call to it.",
        json_schema_extra={"advanced": True, "group": "Discord persona", "provider_key": "persona_provider"})
    # (the wait of the spoken/button "send it?" prompt of a safety hold is the Ask wait,
    # confirm.ask_timeout_s; a timeout keeps the draft pending)
    # In Advanced at the owner's request, the one safety setting there (test_advanced_settings).
    # "safe": the safety hand-off, its holds and the safety prompt lines; "unfiltered": none of them.
    persona_safety: Literal["safe", "unfiltered"] = advanced(
        "safe", group="Discord persona", title="Persona safety",
        description=("Safe mode holds a reply about someone's safety as a draft for you, keeps that topic off for "
                     "30 minutes and avoids flagged topics. Unfiltered treats dark humour as banter and never brings "
                     "up crisis lines or safety advice."),
        labels={"safe": "Safe mode", "unfiltered": "Unfiltered"})
    # which persona profile answers DMs, and how much of it is sent (the Discord tab sets this, under
    # "On Discord, Connor answers as")
    surface: PersonaSurface = Field(
        default_factory=lambda: PersonaSurface(profile="me", detail="full", examples=8, anchors=3),
        json_schema_extra={"hidden": True})

    @field_validator("groups")
    @classmethod
    def _real_groups(cls, v: list[DiscordGroup]) -> list[DiscordGroup]:
        """One entry per channel, and none without a channel ID: the ID is what's navigated by."""
        out: dict[str, DiscordGroup] = {}
        for g in v:
            if g.id:
                out.setdefault(g.id, g)
        return list(out.values())

    @model_validator(mode="after")
    def _reply_model_has_a_provider(self) -> "DiscordSettings":
        """A model saved before providers gets the one the old name rule gave it. The default model
        stays "": it follows Fast, provider included. Done here, not in a raw-file step, because this
        section's default provider is empty, so merging onto the defaults can't hide a missing one."""
        if self.persona_model and not self.persona_provider:
            self.persona_provider = legacy_provider(self.persona_model)
        return self


def section(settings: Any) -> Any:
    """The Discord settings from a Settings object, a SettingsStore, a ToolContext or a Core."""
    s = getattr(settings, "settings", settings)       # ToolContext / Core -> settings
    s = getattr(s, "s", s)                            # SettingsStore -> Settings
    mods = getattr(s, "modules", None)
    if mods is None:
        return None
    if hasattr(mods, "section"):
        return mods.section("discord")
    return getattr(mods, "discord", None)             # plain namespaces (tests)
