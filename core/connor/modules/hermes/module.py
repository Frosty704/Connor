"""Hermes: a separate AI agent on this PC, reached in both directions and used when Connor's own
tools don't cover a request.

Pieces: connor/acp.py (the ACP client connection), service.py (one request at a time: session,
live card, permissions, cancel, the terminal setting), clean.py (reply cleaner, usage), bridge.py
(what Hermes may do in Connor, through scripts/connor_mcp.py), models.py (the session's model list,
matching spoken names), tools.py (hermes_ask eagerly; hermes_status, hermes_cancel,
hermes_new_session, hermes_models, hermes_set_model through tool search), settings.py.
"""
from __future__ import annotations

from ..base import CardKind, Module, Status
from .settings import HermesSettings

# The escalation ladder. One line in the cached prompt prefix, static per settings state, and only
# while the module runs. It mustn't promise a browser the session won't have (see service.py).
LADDER = ("- Use the first that fits and act, without listing options: your own tools; a connected MCP server; "
          "hermes_ask ({reach}); else module_create, or coding_task_start to install an MCP server.")
REACH_BROWSER = "logged-in sites, skills, long jobs"
REACH_NO_BROWSER = "skills, deep research, long jobs"


class HermesModule(Module):
    id = "hermes"
    name = "Hermes"
    description = ("Hand jobs Connor's own tools don't cover to the Hermes agent on this PC, and let Hermes reach "
                   "Connor. You stay in charge of what it may change.")
    version = "1.0"
    default_enabled = False
    settings_model = HermesSettings
    tools = ["connor.modules.hermes.tools"]
    cards = [CardKind("hermes_task", "Hermes", shareable=False)]
    ui = {"order": 87}

    async def start(self, ctx) -> None:
        from .bridge import Bridge
        from .service import HermesService
        svc = HermesService(ctx)
        await ctx.add_service(svc)
        Bridge(ctx, svc).register()

    async def stop(self, ctx) -> None:
        svc = ctx.service("hermes")
        if svc is not None:
            await svc.shutdown()

    def prompt(self, ctx) -> str | None:
        browser = ctx.settings.allow_terminal and ctx.settings.allow_browser
        return LADDER.format(reach=REACH_BROWSER if browser else REACH_NO_BROWSER)

    def status(self, ctx) -> Status:
        svc = ctx.service("hermes")
        if svc is None:
            return Status("err", "Not running")
        return Status(*svc.module_status())


MODULE = HermesModule()
