"""Focus timer tools. Every @tool in a file listed in MODULE.tools belongs to this module: it is
offered to the model only while the module runs."""
from __future__ import annotations

from connor.tools.base import ToolContext, ToolResult, tool


def _svc(ctx: ToolContext):
    return ctx.service("focus_timer")


@tool(name="focus_start",
      description=("Start a focus session (pomodoro). Use for 'focus for 25 minutes', 'start a pomodoro'. "
                   "Without minutes it uses the user's default length."),
      params={"type": "object", "properties": {
          "minutes": {"type": "integer", "minimum": 1, "maximum": 180, "description": "Length in minutes"}}},
      category="info")
async def focus_start(ctx: ToolContext, minutes: int | None = None) -> ToolResult:
    svc = _svc(ctx)
    if svc is None:
        return ToolResult.error("The focus timer isn't running.")
    st = await svc.begin(minutes)
    return ToolResult.text(f"Focus session started: {st['minutes']} minutes.")


@tool(name="focus_status", description="Is a focus session running, and how many minutes are left.", category="info")
async def focus_status(ctx: ToolContext) -> ToolResult:
    svc = _svc(ctx)
    if svc is None:
        return ToolResult.error("The focus timer isn't running.")
    st = svc.state()
    return ToolResult.text(f"{st['minutes_left']} minutes left." if st["running"] else "No focus session is running.")


@tool(name="focus_stop", description="Stop the running focus session early.", category="info")
async def focus_stop(ctx: ToolContext) -> ToolResult:
    svc = _svc(ctx)
    if svc is None:
        return ToolResult.error("The focus timer isn't running.")
    await svc.end("stopped")
    return ToolResult.text("Focus session stopped.")
