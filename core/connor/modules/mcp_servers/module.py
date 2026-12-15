"""MCP servers: connect extra MCP (Model Context Protocol) servers the user adds and offer their
tools to the model as `mcp_<server>_<tool>` (loaded on demand through tool search).

Each server: name, transport (streamable HTTP, legacy SSE, or stdio = a program Connor starts
and owns), on/off, confirmation policy (ask for every call - the default -, ask only for tools
not marked read-only, or never ask), an optional token kept in the Windows keyring (HTTP
header) or keyring-backed environment variables (stdio). npm packages and Python packages
(through uv) can be installed privately into Connor/tools/mcp/ (install.py). A server entry can
carry an integration (integrations/, e.g. foobar2000) that replaces its raw tools with curated
ones. See service.py.
"""
from __future__ import annotations

from ..base import Module, Status
from .settings import MCPServersSettings

PROMPT = ("- Tools of the user's MCP servers are named mcp_<server>_<tool> and load through tool search; "
          "calls may ask the user for confirmation inside the tool. A note on a request naming relevant "
          "tools means: load those (tool search) and use them first.")


class MCPServersModule(Module):
    id = "mcp_servers"
    name = "MCP servers"
    description = ("Connect MCP servers you choose - by URL or as a program Connor starts - and let Connor use "
                   "their tools. Each server's Confirm setting decides whether its calls ask you first.")
    version = "1.1"
    default_enabled = False
    settings_model = MCPServersSettings
    ui = {"order": 90}

    async def start(self, ctx) -> None:
        from .service import MCPServersService
        await ctx.add_service(MCPServersService(ctx.core))

    def prompt(self, ctx) -> str | None:
        svc = ctx.service("mcp_servers")
        if svc is None:
            return None
        parts = ([PROMPT] if svc.has_raw_servers() else []) + svc.prompts()
        return "\n".join(parts) or None

    def turn_hint(self, ctx, text: str) -> str | None:
        svc = ctx.service("mcp_servers")
        return svc.turn_hint(text) if svc is not None else None

    def vocab_words(self, ctx) -> list[str]:
        svc = ctx.service("mcp_servers")
        return svc.vocab_words() if svc is not None else []

    def vocab_bias(self, ctx) -> list[str]:
        svc = ctx.service("mcp_servers")
        return svc.vocab_bias() if svc is not None else []

    def status(self, ctx) -> Status:
        svc = ctx.service("mcp_servers")
        if svc is None:
            return Status("err", "Not running")
        return Status(*svc.status_summary())


MODULE = MCPServersModule()
