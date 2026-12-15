"""Coding-task tools (owned by the coding_agent module; offered only while it runs)."""
from __future__ import annotations

import time

from ...tools.base import ToolContext, ToolResult, tool


def _svc(ctx: ToolContext):
    return ctx.service("coding_agent")


NOT_RUNNING = ToolResult.error("The coding agent module isn't running (Modules tab).")


def _elapsed(d: dict) -> str:
    end = d.get("ended_ts") or time.time()
    m = int((end - float(d.get("started_ts") or end)) // 60)
    return f"{m} min" if m else "under a minute"


def describe(d: dict) -> str:
    """Card data -> a compact status text for the model."""
    st = d["status"].replace("_", " ")
    lines = [f"Coding task in {d['project']} ({d['agent']}): {st}, {_elapsed(d)}."]
    if d.get("model") or d.get("effort"):
        lines.append(f"Model: {d.get('model') or 'agent default'}, effort: {d.get('effort') or 'default'}.")
    if d.get("ask"):
        from .elicit import describe as describe_question
        lines.append(describe_question(d["ask"]["message"], d["ask"]["fields"]))
        lines.append("Waiting for the user's answer - relay the question and answer it with coding_task_answer.")
    if d.get("permission"):
        p = d["permission"]
        lines.append(f"Waiting for the user's permission: {p.get('title')} ({p.get('tool')}).")
    plan = d.get("plan") or []
    if plan:
        done = sum(1 for e in plan if e.get("status") == "completed")
        cur = next((e["content"] for e in plan if e.get("status") == "in_progress"), "")
        lines.append(f"Plan: {done}/{len(plan)} steps done" + (f"; now: {cur}" if cur else "") + ".")
    tools = d.get("tools") or []
    if tools:
        lines.append(f"Tool calls: {d.get('tools_total', len(tools))}; last: {tools[-1]['title']} ({tools[-1]['status']}).")
    if d.get("files_total"):
        lines.append(f"Files changed: {d['files_total']} ({', '.join(d['files'][:8])}).")
    if d.get("error"):
        lines.append(f"Problem: {d['error']}")
    msg = (d.get("message") or "").strip()
    if msg:
        lines.append(("Agent's question: " if d.get("question") else "Agent's latest message: ") + msg[-1500:])
    if d["status"] in ("working", "starting", "needs_permission"):
        lines.append("Still running - don't report results yet.")
    if d.get("restored"):
        lines.append("This task is from before Connor restarted; coding_task_reply continues its session "
                     "(coding_task_close ends it).")
    return "\n".join(lines)


@tool(
    name="coding_task_start",
    description=("Hand a programming job to the user's coding agent: write, fix, refactor, test or explain code in "
                 "one of their configured projects. Use when the user asks to code / fix / refactor / change "
                 "something in a project. Pass the task in full (their words plus the details from the "
                 "conversation). The user may be asked first, depending on the Permissions setting; the agent then "
                "works in the background, may ask for "
                 "permissions, and reports when it is done - never claim results before coding_task_status says "
                 "it finished. One task at a time."),
    params={"type": "object", "properties": {
        "task": {"type": "string", "description": "What the agent should do, complete and specific"},
        "project": {"type": "string", "description": "Project name as the user said it (omit for the default project)"}},
        "required": ["task"]},
    category="pc", eager=True)
async def coding_task_start(ctx: ToolContext, task: str, project: str | None = None) -> ToolResult:
    svc = _svc(ctx)
    if svc is None:
        return NOT_RUNNING
    r = await svc.start_task(task, project, origin="voice", turn_id=ctx.turn_id)
    return ToolResult.text(r["message"]) if r.get("ok") or r.get("declined") else ToolResult.error(r["message"])


@tool(name="coding_task_status",
      description=("Status of the current (or last) coding task: running / waiting for permission / question / done "
                   "/ failed, plan progress, files changed, the agent's latest message. Use for 'how is the coding "
                   "task going', 'is it done', 'what did it change'."),
      category="pc")
async def coding_task_status(ctx: ToolContext) -> ToolResult:
    svc = _svc(ctx)
    if svc is None:
        return NOT_RUNNING
    t = svc.task
    return ToolResult.text(describe(t.card_data()) if t
                           else "No coding task on record: none has run yet, or the last one was closed.")


@tool(name="coding_task_reply",
      description=("Send a follow-up to the coding agent in the same session: answer its question, ask for a change, "
                   "or continue after it finished. Not while it is still working."),
      params={"type": "object", "properties": {"text": {"type": "string", "description": "The message for the agent"}},
              "required": ["text"]},
      category="pc")
async def coding_task_reply(ctx: ToolContext, text: str) -> ToolResult:
    svc = _svc(ctx)
    if svc is None:
        return NOT_RUNNING
    r = await svc.reply(text)
    return ToolResult.text(r["message"]) if r.get("ok") else ToolResult.error(r["message"])


@tool(name="coding_task_answer",
      description=("Answer the question the coding agent is waiting on (coding_task_status shows it with its fields "
                   "and choices). Give `answers` as {field key or title: value} - choices by their title or number, "
                   "yes/no for switches - or the user's words in `text` when the question has one field or the user "
                   "answered every field in order (e.g. 'A, B'). decline=true when the user doesn't want to answer."),
      params={"type": "object", "properties": {
          "answers": {"type": "object", "description": "Field -> value"},
          "text": {"type": "string", "description": "The user's answer as said"},
          "decline": {"type": "boolean"}}},
      category="pc", eager=True)
async def coding_task_answer(ctx: ToolContext, answers: dict | None = None, text: str | None = None,
                             decline: bool = False) -> ToolResult:
    svc = _svc(ctx)
    if svc is None:
        return NOT_RUNNING
    r = await svc.answer(values=answers, text=text, action="decline" if decline else "accept")
    return ToolResult.text(r["message"]) if r.get("ok") else ToolResult.error(r["message"])


@tool(name="coding_task_close",
      description=("End the current or last coding task's session so it can't be continued (stops it first if it "
                   "is still working). delete=true also removes the conversation from the coding agent's own "
                   "session history - the user is asked first."),
      params={"type": "object", "properties": {"delete": {"type": "boolean"}}},
      category="pc")
async def coding_task_close(ctx: ToolContext, delete: bool = False) -> ToolResult:
    svc = _svc(ctx)
    if svc is None:
        return NOT_RUNNING
    r = await svc.close_session(delete=delete)
    return ToolResult.text(r["message"]) if r.get("ok") or r.get("declined") else ToolResult.error(r["message"])


@tool(name="coding_task_cancel", description="Cancel the running coding task (the agent stops what it is doing).",
      category="pc")
async def coding_task_cancel(ctx: ToolContext) -> ToolResult:
    svc = _svc(ctx)
    if svc is None:
        return NOT_RUNNING
    r = await svc.cancel("user")
    return ToolResult.text(r["message"]) if r.get("ok") else ToolResult.error(r["message"])


@tool(name="coding_agent_models",
      description=("The models, reasoning effort levels and modes the coding agent offers, which ones the current task "
                   "uses, and the saved defaults. Use before switching when unsure what's available."),
      params={"type": "object", "properties": {
          "refresh": {"type": "boolean", "description": "Ask the agent again instead of using the remembered list"}}},
      category="pc")
async def coding_agent_models(ctx: ToolContext, refresh: bool = False) -> ToolResult:
    svc = _svc(ctx)
    if svc is None:
        return NOT_RUNNING
    r = await svc.get_options(refresh=refresh)
    if not r.get("ok"):
        return ToolResult.error(r.get("error") or "Unavailable.")
    out = [f"Agent: {r['agent']}" + (" (current task)" if r["live"] else "")]
    for kind, label in (("model", "Models"), ("effort", "Effort levels"), ("mode", "Modes")):
        o = r.get(kind)
        if o:
            out.append(f"{label} (now: {o['current_name']}): " + ", ".join(c["name"] for c in o["choices"]))
    d = r["defaults"]
    out.append(f"Defaults for new tasks: model {d['model'] or 'agent default'}, effort {d['effort'] or 'agent default'}.")
    return ToolResult.text("\n".join(out))


@tool(name="coding_agent_set_model",
      description=("Change which model and/or reasoning effort the coding agent uses. Applies to the running task's "
                   "session right away (if there is one); with make_default=true - or when no task is open - it is "
                   "also saved as the default for new tasks. Model names may be spoken loosely; if it returns "
                   "'Did you mean', ask the user."),
      params={"type": "object", "properties": {
          "model": {"type": "string", "description": "Model name as the user said it"},
          "effort": {"type": "string", "description": "Reasoning effort, e.g. low, medium, high, max, default"},
          "make_default": {"type": "boolean", "description": "Also save as the default for new tasks"}}},
      category="pc")
async def coding_agent_set_model(ctx: ToolContext, model: str | None = None, effort: str | None = None,
                                 make_default: bool = False) -> ToolResult:
    svc = _svc(ctx)
    if svc is None:
        return NOT_RUNNING
    r = await svc.set_options(model=model, effort=effort, default=make_default)
    return ToolResult.text(r["message"]) if r.get("ok") else ToolResult.error(r["message"])


@tool(name="coding_task_list", description="Recent coding tasks with their outcome.",
      category="pc")
async def coding_task_list(ctx: ToolContext) -> ToolResult:
    svc = _svc(ctx)
    if svc is None:
        return NOT_RUNNING
    items = svc.list_tasks()
    if not items:
        return ToolResult.text("No coding tasks yet.")
    return ToolResult.text("\n".join(
        f"- {h['project']}: {h['task'][:120]} -> {h['status'].replace('_', ' ')}"
        + (f", {h['files_total']} files changed" if h.get("files_total") else "")
        + (f" ({h['error'][:120]})" if h.get("error") else "") for h in items[:10]))
