"""Focus timer: start a focus session ("focus for 25 minutes"), Connor says when it is over.

The pieces of a module: the settings model (stored at settings.modules.focus_timer), the Module
subclass exported as MODULE, a service started with the module (service.py), tools (tools.py,
offered to the model only while the module runs) and a card kind (drawn by ui.js).
"""
from __future__ import annotations

from pydantic import BaseModel, Field

from connor.modules.base import CardKind, Module, Status


class FocusSettings(BaseModel):
    minutes: int = Field(25, ge=1, le=180, title="Focus length", description="Minutes per focus session")
    announce: bool = Field(True, title="Announce the end", description="Say when a focus session is over")


class FocusTimerModule(Module):
    id = "focus_timer"
    name = "Focus timer"
    description = "A pomodoro-style focus timer: start a focus session by voice and Connor tells you when it is over."
    settings_model = FocusSettings
    tools = [".tools"]                               # relative to this package
    cards = [CardKind("focus_timer", "focus")]
    ui = {"order": 120}

    async def start(self, ctx) -> None:
        from .service import FocusService
        await ctx.add_service(FocusService(ctx))

    def prompt(self, ctx) -> str:
        return "- Focus timer: focus_start (optionally minutes), focus_status, focus_stop."

    def status(self, ctx) -> Status:
        svc = ctx.service("focus_timer")
        if svc is None:
            return Status("err", "Not running")
        st = svc.state()
        if st["running"]:
            return Status("on", f"Focusing · {st['minutes_left']} min left")
        return Status("on", "Ready")


MODULE = FocusTimerModule()
