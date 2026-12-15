"""Discord: send DMs and images through a hidden background Discord client, and (optionally)
reply to friends in the user's own texting style (the persona).

Package layout:
  common.py        pure name helpers shared by bridge/ and tools/ (no cycles)
  settings.py      settings.modules.discord (DiscordSettings, DiscordFriend, section())
  bridge/          service "discord_bridge": the chosen Discord build on a hidden desktop via UI Automation
                   (docs/discord-bridge.md, docs/discord-bridge-internals.md)
  persona/         service "persona": style profile, drafts / auto-replies, DM history search
                   (docs/discord-persona.md); data in data/persona/ and the persona_* DB tables
  tools/           send.py (discord_send_message), image.py (discord_send_image), persona.py
                   (drafts / read DM / status / pause), history.py (search + read imported history)

Contributions: the Discord sub-tab of Chat and the Discord tab, id "persona" (app/renderer/modules/discord.js,
discord-persona-tab.js),
the discord_draft / discord_autoreply cards (routed to the friend's conversation, replayed from
the persona log), friends' names + aliases for speech recognition, the Discord prompt rule.
Every send is confirm-gated; whether it waits for a yes or goes after N s unless stopped is the
core Confirmations setting of its kind (connor/confirm_policy.py; images: 5 s soft send by default).
"""
from __future__ import annotations

from ..base import CardKind, Module, Requires, Status
from .settings import DiscordSettings


def friend_conversation(data: dict) -> str | None:
    """discord_* cards belong to the friend's DM conversation ("discord:<name>")."""
    friend = (data or {}).get("friend")
    return f"discord:{str(friend).lower()}" if friend else None


PROMPT = ("- Discord: messages and images go to friends' DMs or group DMs by name (discord_send_message / "
          "discord_send_image, confirmed inside the tool). Only send exactly the message the user dictated (fix obvious "
          "speech-to-text errors in names only if you are confident); never invent message content. "
          "Friend names may be misheard - pass them as heard, the tools match them to the friends list.")


class DiscordModule(Module):
    id = "discord"
    name = "Discord"
    description = ("Send DMs and images through a hidden background Discord client, and let the persona draft "
                   "or send replies to friends in your own texting style.")
    version = "1.0"
    default_enabled = True
    settings_model = DiscordSettings
    requires = Requires(platform="win32")      # UI Automation + hidden desktops
    tools = ["connor.modules.discord.tools.send", "connor.modules.discord.tools.image",
             "connor.modules.discord.tools.persona", "connor.modules.discord.tools.history"]
    cards = [CardKind("discord_draft", "discord", conversation=friend_conversation, replay=False, shareable=False),
             CardKind("discord_autoreply", "discord", conversation=friend_conversation, replay=False, shareable=False)]
    ui = {"order": 60, "tab": {"id": "persona", "label": "Discord"}, "chat_subtabs": True}

    async def start(self, ctx) -> None:
        from .bridge.service import DiscordBridge
        from .persona.service import PersonaService
        await ctx.add_service(DiscordBridge(ctx.core))
        await ctx.add_service(PersonaService(ctx.core))

    def prompt(self, ctx) -> str:
        return PROMPT

    def vocab_words(self, ctx) -> list[str]:
        out: list[str] = []
        for f in (getattr(ctx.settings, "friends", None) or []):
            out.append(f.name)
            out += list(f.aliases or [])
        out += [g.name for g in (getattr(ctx.settings, "groups", None) or []) if g.name]
        return out

    def status(self, ctx) -> Status:
        b = ctx.service("discord_bridge")
        p = ctx.service("persona")
        if b is None:
            return Status("err", "Not running")
        st = b.readiness()
        persona = ""
        if p is not None:
            persona = " · persona " + ("off" if not p.enabled else "paused" if p.paused else "on")
        detail = b.status.get("last_error") or ""
        if st == "ready":
            return Status("on", "Background client ready" + persona, detail)
        if st == "starting":
            return Status("warn", "Starting background client" + persona, detail)
        if st == "not_logged_in":
            return Status("warn", "Log in to background Discord" + persona, "Discord tab -> Show, log in, Hide.")
        if st == "visible":
            return Status("warn", "Background client shown" + persona, "Press Hide in the Discord tab to let it send.")
        if st == "off":
            return Status("on", "Ready (client starts when needed)" + persona, detail)
        return Status("err", f"Background client {st}" + persona, detail)


MODULE = DiscordModule()
