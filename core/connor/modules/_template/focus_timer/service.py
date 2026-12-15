"""The focus timer's state: one session at a time, run as a background task of the module."""
from __future__ import annotations

import asyncio
import math
import time


class FocusService:
    name = "focus_timer"                             # core.services["focus_timer"] while the module runs

    def __init__(self, ctx) -> None:
        self.ctx = ctx
        self.ends_at: float | None = None
        self.minutes = 0
        self._task: asyncio.Task | None = None

    async def start(self) -> None:
        # hub commands for ui.js; removed automatically when the module stops
        self.ctx.command("focus_timer.status")(lambda data, client: self.state())
        self.ctx.command("focus_timer.start")(lambda data, client: self.begin((data or {}).get("minutes")))
        self.ctx.command("focus_timer.stop")(lambda data, client: self.end("stopped"))

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()

    def state(self) -> dict:
        left = max(0.0, (self.ends_at or 0) - time.time())
        return {"running": self.ends_at is not None, "minutes": self.minutes,
                "minutes_left": math.ceil(left / 60) if self.ends_at else 0, "ends_at": self.ends_at}

    async def begin(self, minutes: float | None = None) -> dict:
        self.minutes = int(minutes or self.ctx.settings.minutes)
        self.ends_at = time.time() + self.minutes * 60
        if self._task is not None:
            self._task.cancel()
        self._task = self.ctx.spawn(self._run(self.minutes * 60), name="focus-timer")
        await self.ctx.card("focus_timer", {"minutes": self.minutes, "ends_at": self.ends_at, "state": "running"})
        return self.state()

    async def end(self, why: str = "stopped") -> dict:
        if self._task is not None and self._task is not asyncio.current_task():
            self._task.cancel()
        self._task, self.ends_at = None, None
        self.ctx.set_status("on", "Ready")
        return {**self.state(), "ended": why}

    async def _run(self, seconds: float) -> None:
        await asyncio.sleep(seconds)
        self.ends_at = None
        self._task = None
        await self.ctx.card("focus_timer", {"minutes": self.minutes, "ends_at": None, "state": "done"})
        await self.ctx.notify("Focus session over", f"{self.minutes} minutes done.")
        if self.ctx.settings.announce:
            await self.ctx.say("Your focus session is over. Time for a break.")
