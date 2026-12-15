"""Integration API: what a curated MCP-server integration implements, and the context it gets.

    class NotesIntegration(Integration):
        id = "notes"                                   # = package name
        name = "Notes server"
        settings_model = NotesSettings                 # stored in the server's integration_settings
        preset = {"name": "notes", "url": "http://127.0.0.1:8810/mcp", "transport": "http"}
        tools_module = "connor.modules.mcp_servers.integrations.notes.tools"   # defines TOOLS = ToolSet()

        async def attach(self, ictx):
            await ictx.add_service(NotesService(ictx))

    INTEGRATION = NotesIntegration()

Curated tools call the server through `ictx.client` (the connection the mcp_servers service owns
for that server entry - there is never a second one) and `await ictx.connect()` to (re)connect.
"""
from __future__ import annotations

import asyncio
import inspect
import logging
from typing import TYPE_CHECKING, Any, Awaitable, Callable

from pydantic import BaseModel

from ....cards import CardKind
from ....tools.base import ToolSpec
from ...base import Status

if TYPE_CHECKING:  # pragma: no cover
    from ..service import MCPServersService, ServerConn

MODULE_ID = "mcp_servers"


# --------------------------------------------------------------------------- tools
class ToolSet:
    """Collects an integration's tools (same decorator as connor.tools.base.tool). They are
    registered while the integration is attached and removed when it detaches."""

    def __init__(self) -> None:
        self.specs: list[ToolSpec] = []

    def tool(self, name: str, description: str, params: dict | None = None, *, category: str = "misc",
             smart: bool | str = False, enabled: Callable | None = None, eager: bool = False):
        params = params or {"type": "object", "properties": {}}

        def deco(fn):
            self.specs = [s for s in self.specs if s.name != name]
            self.specs.append(ToolSpec(name, description.strip(), params, fn, category, smart, enabled,
                                       module=MODULE_ID, eager=eager))
            return fn
        return deco

    def names(self) -> list[str]:
        return [s.name for s in self.specs]


# --------------------------------------------------------------------------- the integration
class Integration:
    id: str = ""
    name: str = ""
    description: str = ""
    hint: str = ""                                   # one line of help under its settings
    settings_model: type[BaseModel] | None = None
    preset: dict = {}                                # default server entry for its "Preset:" Kind
    needs_connection: bool = True                    # False: attached while the server is enabled
    raw_tools: bool = False                          # also offer the raw mcp_<name>_* tools
    reconnects_itself: bool = False                  # True: it reconnects on demand (ictx.connect), so the
                                                     # service doesn't retry a failed connect on its own
    tools_module: str = ""                           # dotted module with TOOLS = ToolSet()
    cards: list[CardKind] = []

    async def attach(self, ictx: "IntegrationContext") -> None:
        """Bring it up (services, commands). Raise to fail (shown on the server entry)."""

    async def detach(self, ictx: "IntegrationContext") -> None:
        """Undo what attach did that the context doesn't track."""

    def prompt(self, ictx: "IntegrationContext") -> str | None:
        return None

    def vocab_words(self, ictx: "IntegrationContext") -> list[str]:
        return []

    def vocab_bias(self, ictx: "IntegrationContext") -> list[str]:
        return []

    def status(self, ictx: "IntegrationContext") -> Status | None:
        """LED + text shown for the server entry (None = the plain connection state)."""
        return None

    def info(self, ictx: "IntegrationContext") -> dict:
        """Extra fields for the UI (mcp_servers.status -> integration.info)."""
        return {}

    def on_settings(self, ictx: "IntegrationContext", new: Any, old: Any) -> None:
        """integration_settings changed (the connection is kept)."""

    async def on_connection(self, ictx: "IntegrationContext", connected: bool) -> None:
        """The server entry connected (also after a reconnect) or a connect attempt failed."""

    def preset_entry(self) -> dict:
        entry = {"transport": "http", "enabled": True, "confirm": "never", **dict(self.preset or {}),
                 "integration": self.id}
        if self.settings_model is not None:
            entry["integration_settings"] = self.settings_model().model_dump()
        return entry


# --------------------------------------------------------------------------- the context
class IntegrationContext:
    """An attached integration's handle on its server connection and the core. Everything
    registered through it is undone when it detaches."""

    def __init__(self, host: "MCPServersService", conn: "ServerConn", integration: Integration) -> None:
        self.host = host
        self.conn = conn
        self.integration = integration
        self.core = host.core
        self.hub = host.core.hub
        self.server_name = conn.cfg.name
        self.log = logging.getLogger(f"connor.modules.mcp_servers.integrations.{integration.id}")
        self._commands: list[str] = []
        self._services: list[Any] = []
        self._tasks: set[asyncio.Task] = set()
        self._cleanups: list[Callable[[], Any]] = []
        self._settings_cache: tuple[Any, Any] | None = None

    # ------------------------------------------------------------------ server + settings
    @property
    def server(self):
        """The server entry (MCPServer), always the current one."""
        return self.conn.cfg

    @property
    def settings(self) -> Any:
        raw = dict(self.conn.cfg.integration_settings or {})
        model = self.integration.settings_model
        if model is None:
            return raw
        if self._settings_cache is None or self._settings_cache[0] != raw:
            self._settings_cache = (raw, model.model_validate(raw))
        return self._settings_cache[1]

    async def update_settings(self, patch: dict) -> Any:
        await self.host.update_integration_settings(self.server_name, patch)
        return self.settings

    # ------------------------------------------------------------------ the connection
    @property
    def client(self):
        """The server's MCPClient (owned by the mcp_servers service), or None."""
        return self.conn.client

    @property
    def connected(self) -> bool:
        c = self.conn.client
        return self.conn.state == "connected" and c is not None and c.connected

    @property
    def last_error(self) -> str:
        c = self.conn.client
        return self.conn.error or (c.last_error if c is not None else "") or ""

    async def connect(self, force: bool = False) -> bool:
        """Connected now? Reconnects through the mcp_servers service when not (force: always)."""
        return await self.host.ensure_connected(self.conn, force=force)

    async def mark_lost(self, reason: str) -> None:
        """The integration saw the connection fail: show it; the next connect() reconnects."""
        await self.host.mark_lost(self.conn, reason)

    def status_changed(self) -> None:
        self.host.schedule_emit()

    # ------------------------------------------------------------------ hub / core
    def command(self, name: str):
        def deco(fn):
            self.hub.command(name)(fn)
            self._commands.append(name)
            return fn
        return deco

    def service(self, name: str) -> Any:
        return self.core.services.get(name)

    async def add_service(self, svc: Any, start: bool = True) -> Any:
        if start and hasattr(svc, "start"):
            r = svc.start()
            if inspect.isawaitable(r):
                await r
        self.core.services[svc.name] = svc
        self._services.append(svc)
        return svc

    async def card(self, kind: str, data: dict, turn_id: str | None = None) -> str:
        return await self.hub.card(kind, data, turn_id=turn_id)

    async def emit(self, type: str, data: dict | None = None) -> None:
        await self.hub.emit(type, data)

    def spawn(self, coro: Awaitable, name: str | None = None) -> asyncio.Task:
        t = asyncio.get_running_loop().create_task(coro, name=name or f"integration-{self.integration.id}")
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)
        return t

    def add_cleanup(self, fn: Callable[[], Any]) -> None:
        self._cleanups.append(fn)

    async def _teardown(self, timeout: float = 5.0) -> None:
        for t in list(self._tasks):
            t.cancel()
        for svc in reversed(self._services):
            try:
                r = svc.stop() if hasattr(svc, "stop") else None
                if inspect.isawaitable(r):
                    await asyncio.wait_for(r, timeout)
            except Exception:
                self.log.exception("stopping %s failed", getattr(svc, "name", svc))
            if self.core.services.get(getattr(svc, "name", None)) is svc:
                self.core.services.pop(svc.name, None)
        self._services.clear()
        for fn in reversed(self._cleanups):
            try:
                r = fn()
                if inspect.isawaitable(r):
                    await asyncio.wait_for(r, timeout)
            except Exception:
                self.log.exception("integration cleanup failed")
        self._cleanups.clear()
        for name in self._commands:
            self.hub.handlers.pop(name, None)
        self._commands.clear()
