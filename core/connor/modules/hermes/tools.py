"""Tools for the Hermes module. hermes_ask is the only eager one: the others load through tool search."""
from __future__ import annotations

from ...tools.base import ToolContext, ToolResult, tool
from . import clean
from .settings import MAX_RESULT_CHARS

NOT_RUNNING = ToolResult.error("The Hermes module isn't running (Modules tab).")
SHOWN = " The user sees this on screen with an error sound: don't read it out, just say it didn't go through."
MAX_MODELS_LISTED = 40


def _svc(ctx: ToolContext):
    return ctx.service("hermes")


@tool(name="hermes_ask",
      description="Give a task to Hermes, a separate agent. It can't see this chat: state the task in full. It picks "
                  "where files go and gives the path: name a folder only if the user did, and send them by that path.",
      params={"type": "object", "properties": {"task": {"type": "string"}}, "required": ["task"]},
      category="pc", eager=True)
async def hermes_ask(ctx: ToolContext, task: str) -> ToolResult:
    svc = _svc(ctx)
    if svc is None:
        return NOT_RUNNING
    if ctx.turn_id and ctx.turn_id in svc.hop_turns:
        return ToolResult.error("This request came from Hermes, so it can't go back to Hermes.")
    r = await svc.ask(task, ctx.turn_id)
    status = r.get("status")
    if status == "working":
        return ToolResult.text("Hermes is working on it and reports by itself when done: its result then comes to "
                               "you in a follow-up, so finish the rest of the request there. Say so now; don't guess "
                               "the result or call Hermes again. hermes_status shows it.")
    if status == "busy":
        return ToolResult.error(r["error"])
    if status == "done":
        out = clean.wrap_untrusted(r.get("message") or "(no reply text)", MAX_RESULT_CHARS)
        if r.get("question"):
            out += "\nHermes is asking something: ask the user, then send their answer with hermes_ask."
        return ToolResult.text(out)
    if status == "cancelled":
        return ToolResult.text("The Hermes request was cancelled.")
    return ToolResult.error((r.get("error") or "Hermes couldn't do that.") + SHOWN)


@tool(name="hermes_status",
      description="The current or last Hermes request: running, waiting for permission, done or failed, its tools "
                  "and its reply. Use for 'what did Hermes find', 'is Hermes done'.",
      category="pc")
async def hermes_status(ctx: ToolContext) -> ToolResult:
    svc = _svc(ctx)
    if svc is None:
        return NOT_RUNNING
    t = svc.task
    if t is None:
        return ToolResult.text("No Hermes request yet.")
    d = t.card_data()
    tools = d["tools"]
    lines = [f"Hermes request: {t.task[:300]}", f"Status: {d['status'].replace('_', ' ')}."]
    if tools:
        lines.append(f"Tool calls: {d['tools_total']}; last: {tools[-1]['title'][:120]} ({tools[-1]['status']}).")
    if d["permission"]:
        lines.append(f"Waiting for the user's OK: {d['permission']['title']}")
    if d["error"]:
        lines.append(f"Problem: {d['error']}")
    if d["message"]:
        lines.append(clean.wrap_untrusted(d["message"], MAX_RESULT_CHARS))
    return ToolResult.text("\n".join(lines))


@tool(name="hermes_cancel", description="Stop the request Hermes is working on.", category="pc")
async def hermes_cancel(ctx: ToolContext) -> ToolResult:
    svc = _svc(ctx)
    if svc is None:
        return NOT_RUNNING
    r = await svc.cancel("user")
    return ToolResult.text(r["message"]) if r.get("ok") else ToolResult.error(r["message"])


@tool(name="hermes_models",
      description="The models Hermes can use, the one it's on and the saved default.",
      params={"type": "object", "properties": {
          "find": {"type": "string", "description": "Only models whose name is like this"},
          "refresh": {"type": "boolean", "description": "Ask Hermes again instead of using the remembered list"}}},
      category="pc")
async def hermes_models(ctx: ToolContext, find: str | None = None, refresh: bool = False) -> ToolResult:
    svc = _svc(ctx)
    if svc is None:
        return NOT_RUNNING
    r = await svc.list_models(refresh=refresh)
    if not r["choices"]:
        return ToolResult.error(r["problem"] or "No list of Hermes's models yet. Ask again with refresh.")
    names = svc.model_labels(r["choices"], find)
    out = [f"Now: {r['current_name'] or 'unknown'}.", f"Default: {r['default_name'] or 'Hermes own setting'}."]
    out.append("Models: " + (", ".join(names[:MAX_MODELS_LISTED]) or "none like that") + ".")
    if len(names) > MAX_MODELS_LISTED:
        out.append(f"And {len(names) - MAX_MODELS_LISTED} more: use find to narrow it.")
    return ToolResult.text("\n".join(out))


@tool(name="hermes_set_model",
      description="Change Hermes's model; it stays until changed. Give the name as the user said it. If it answers "
                  "'Did you mean', ask the user.",
      params={"type": "object", "properties": {
          "model": {"type": "string"},
          "own_setting": {"type": "boolean", "description": "Go back to Hermes's own setting instead"}}},
      category="pc")
async def hermes_set_model(ctx: ToolContext, model: str | None = None, own_setting: bool = False) -> ToolResult:
    svc = _svc(ctx)
    if svc is None:
        return NOT_RUNNING
    if ctx.turn_id and ctx.turn_id in svc.hop_turns:
        return ToolResult.error("This request came from Hermes, so it can't change Hermes's model.")
    r = await svc.set_model(model, own_setting=own_setting)
    return ToolResult.text(r["message"]) if r.get("ok") or r.get("declined") else ToolResult.error(r["message"])


@tool(name="hermes_new_session",
      description="Start Hermes on a fresh session with its next request. Use when Hermes needs a new session after a "
                  "restart, or the user wants a clean start. Nothing is sent again.",
      params={"type": "object", "properties": {"delete": {"type": "boolean", "description": "Also remove the old one from Hermes's history"}}},
      category="pc")
async def hermes_new_session(ctx: ToolContext, delete: bool = False) -> ToolResult:
    svc = _svc(ctx)
    if svc is None:
        return NOT_RUNNING
    r = await svc.new_session(delete=delete)
    return ToolResult.text(r["message"]) if r.get("ok") else ToolResult.error(r["message"])
