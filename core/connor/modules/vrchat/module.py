"""VRChat: the chatbox over OSC. Connor's replies, live-translation lines, and the user's own speech.

The service (service.py) listens to hub events only - `chat.user` / `chat.delta` / `chat.done` /
`state` from the agent and `interpreter.subtitle` / `interpreter.stopped` from the
live_translation module - so it works with or without that module and imports neither.
Speech to the chatbox (speech.py) has its own hotkey and VR action, and never involves the agent.
Future VRChat features (e.g. VRChat API access) belong in this package too.

Settings: settings.modules.vrchat (settings.py). Hub commands: vrchat.test, vrchat.status,
vrchat.speech.press. Event: vrchat.speech.
"""
from __future__ import annotations

from ..base import Module, Status
from .settings import VRChatSettings

VR_ACTION = "chatbox_talk"          # /actions/connor/in/chatbox_talk in vr/actions.json


class VRChatModule(Module):
    id = "vrchat"
    name = "VRChat"
    description = ("Connor's replies in your VRChat chatbox over OSC, with a typing bubble while it thinks; "
                   "live-translation lines can go there too. Your own speech can go there on its own bind, "
                   "translated if you like, without calling Connor.")
    version = "1.1"
    default_enabled = False
    settings_model = VRChatSettings
    ui = {"order": 50}

    async def start(self, ctx) -> None:
        from .service import VRChatService
        svc = await ctx.add_service(VRChatService(ctx.core))
        ctx.on_vr_action(VR_ACTION, svc.speech.pressed)
        self._bind_hotkey(ctx)

    @staticmethod
    def _bind_hotkey(ctx) -> None:
        svc, s = ctx.service("vrchat"), ctx.settings
        if svc is not None:
            ctx.on_hotkey("speech", s.speech_hotkey if s.speech_enabled else "", svc.speech.pressed)

    def on_settings(self, ctx, new, old) -> None:
        if (new.speech_hotkey, new.speech_enabled) != (old.speech_hotkey, old.speech_enabled):
            self._bind_hotkey(ctx)

    def status(self, ctx) -> Status:
        svc = ctx.service("vrchat")
        s = ctx.settings
        if svc is None:
            return Status("err", "Not running")
        problem = svc.speech.check()
        if problem:
            return Status("warn", "Speech to chatbox can't run", problem)
        err = getattr(svc.sender, "last_error", "") or ""
        if err:
            return Status("warn", "OSC send failed", err)
        if not s.chatbox_enabled:
            if s.speech_enabled:
                return Status("on", f"Speech -> {s.host}:{s.port}", "Your speech goes to the chatbox; Connor's replies don't.")
            return Status("off", "Chatbox off", "The module runs but the chatbox output is switched off.")
        return Status("on", f"Chatbox -> {s.host}:{s.port}")


MODULE = VRChatModule()
