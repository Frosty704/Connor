"""Coding agent: hand programming jobs to an Agent Client Protocol (ACP) coding agent - any agent
that speaks ACP over stdio - working in one of the user's project folders.

Pieces: connor/acp.py (the ACP client connection), service.py (one task at a time: session, live card,
permissions, questions, follow-ups, time limits, restarts), elicit.py (the agent's questions),
options.py (model, effort and mode options), speech.py (what may be said aloud), tools.py
(coding_task_start / status / reply / answer / close / cancel / list, coding_agent_models,
coding_agent_set_model), settings.py (agents, projects, policy).
"""
from __future__ import annotations

from ..base import CardKind, Module, Status
from .settings import CodingAgentSettings

PROMPT = (
    "- Coding tasks: when the user asks to write, fix, refactor, test or change code in one of their projects, "
    "use coding_task_start with the complete task (the coding agent works in the background; the user may be "
    "asked first). Don't claim results before coding_task_status reports it finished; say it's running instead. The "
    "agent's permission requests and questions reach the user directly - relay them if asked, and answer the "
    "agent with coding_task_reply. When the agent asks a question (status needs input, a form in "
    "coding_task_status), read it to the user briefly and send their answer with coding_task_answer. The last "
    "task survives restarts: coding_task_reply continues it, coding_task_cancel stops a running one, "
    "coding_task_close ends its session (delete=true also removes it from the agent's history). To change the agent's model or reasoning effort use coding_agent_set_model "
    "(make_default when the user wants it kept); coding_agent_models lists what's available. Simple questions "
    "about code you can answer yourself don't need a task.")


def _sync_secrets(cfg) -> bool:
    """List the keyring secrets the agents' environments reference (`secret:<name>`) in the Keys tab,
    and only those."""
    from ... import secrets
    wanted: dict[str, str] = {}
    for a in (cfg.agents if cfg is not None else []):
        for var, name in a.secret_refs().items():
            wanted.setdefault(name, f"Coding agent '{a.name}': {var}")
    return secrets.sync_owned("coding_agent", wanted)


class CodingAgentModule(Module):
    id = "coding_agent"
    name = "Coding agent"
    description = ("Hand programming tasks to a coding agent (any Agent Client Protocol agent) working in your "
                   "project folders. You approve each task; the Permissions setting decides what it may do without asking.")
    version = "1.0"
    default_enabled = False
    settings_model = CodingAgentSettings
    tools = ["connor.modules.coding_agent.tools"]
    cards = [CardKind("coding_task", "coding", shareable=False)]
    ui = {"order": 85}

    async def start(self, ctx) -> None:
        from .service import CodingAgentService
        _sync_secrets(ctx.settings)
        await ctx.add_service(CodingAgentService(ctx))

    def on_settings(self, ctx, new, old) -> None:
        if _sync_secrets(new):
            from ... import secrets
            ctx.hub.emit_threadsafe("secrets", secrets.status())

    def prompt(self, ctx) -> str | None:
        return PROMPT if ctx.settings.agents else None

    def vocab_words(self, ctx) -> list[str]:
        return [p.name for p in ctx.settings.projects]

    def status(self, ctx) -> Status:
        svc = ctx.service("coding_agent")
        if svc is None:
            return Status("err", "Not running")
        return Status(*svc.module_status())


MODULE = CodingAgentModule()
